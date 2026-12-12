"""RaiEdition Köprü · kurulum. Arkadaşlara gönderilen tek exe.

İlk açılışta (ya da yeni sürümde) şık bir pencerede köprüyü %LocalAppData%\\RaiEdition\\Uygulama klasörüne
kurar, gerekiyorsa WebView2'yi Microsoft'tan indirip kurar, hattın en iyi yöntemini bulur, Başlat menüsüne
ve Windows açılışına ekler. Sonraki açılışlarda pencere çıkmaz, kurulu köprü doğrudan başlar.
Yönetici izni istemez. Python ayarına ve sistem DNS'ine dokunmaz.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

VERSION = "3.0.6"
RES = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APPDIR = Path(os.environ["LOCALAPPDATA"]) / "RaiEdition" / "Uygulama"
EXE = APPDIR / "RaiEdition.exe"
API = "http://127.0.0.1:8880"
WV2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"  # Microsoft'un resmi WebView2 kurulumu
WV2_ID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32


def _brand() -> str:
    """Arkadaşa özel kurulumda imza yazısı (paylasim.ps1 -Marka SYCES); yoksa RaiEdition."""
    try:
        b = (RES / "marka.txt").read_text(encoding="utf-8").strip()
        return b[:24] or "RaiEdition"
    except OSError:
        return "RaiEdition"


BRAND = _brand()

# ---------------------------------------------------------------- renkler (panelle aynı)
KEY, BG = "#010203", "#050506"
TXT, DIM, FAINT = "#ffffff", "#8d8d93", "#4b4b52"
LINE, HALO, HALO2 = "#232327", "#2c2c31", "#141416"
OK, BAD = "#8CFFC1", "#FF8A9B"
W0, H0 = 540, 340


def mix(a: str, b: str, t: float) -> str:
    t = max(0.0, min(1.0, t))
    x = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    y = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(round(p + (q - p) * t) for p, q in zip(x, y))


def ease(t: float) -> float:  # cubic-bezier(.22,1,.36,1) yaklaşığı
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 4


# ---------------------------------------------------------------- sistem yardımcıları
def installed_version() -> str | None:
    try:
        return (APPDIR / "surum.txt").read_text(encoding="utf-8").strip() if EXE.exists() else None
    except OSError:
        return None


def webview2_version() -> str | None:
    import winreg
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


class _PE32(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong), ("th32ProcessID", ctypes.c_ulong),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong),
                ("th32ParentProcessID", ctypes.c_ulong), ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_ulong),
                ("szExeFile", ctypes.c_wchar * 260)]


def stop_installed() -> None:
    """Güncellemede: kurulu klasörden çalışan köprüyü ve paneli kapat (dosyalar kilitli kalmasın)."""
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    pids = []
    pe = _PE32()
    pe.dwSize = ctypes.sizeof(_PE32)
    ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
    while ok:
        if pe.szExeFile.lower() in ("raiedition.exe", "raipanel.exe") and pe.th32ProcessID != os.getpid():
            h = k32.OpenProcess(0x1000, False, pe.th32ProcessID)
            if h:
                buf = ctypes.create_unicode_buffer(1024)
                n = wt.DWORD(1024)
                # yol bazen farklı yazılır (kısa ad, sanal klasör): klasör adıyla eşleştir
                path = buf.value.lower() if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) else ""
                if path.startswith(str(APPDIR).lower()) or "\\raiedition\\uygulama\\" in path:
                    pids.append(pe.th32ProcessID)
                k32.CloseHandle(h)
        ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
    k32.CloseHandle(ctypes.c_void_p(snap))
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if pids:
        time.sleep(0.8)


# Windows'ta bir proxy açıksa urllib 127.0.0.1 isteklerini bile ona yollar ve cevap hiç gelmez
# (kurulum "Köprü başlatılıyor"da takılıyordu). Köprüyle ve şifreli DNS ile konuşurken proxy kullanılmaz.
NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(path: str, data: dict | None = None, timeout: float = 5) -> dict:
    req = urllib.request.Request(API + path, data=None if data is None else json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json", "X-Rai": "1"})
    with NOPROXY.open(req, timeout=timeout) as r:
        return json.loads(r.read())


def read_ports() -> tuple[int, int]:
    try:
        c = json.loads((APPDIR / "ayarlar.json").read_text(encoding="utf-8"))
        return int(c.get("ui_port") or 8880), int(c.get("proxy_port") or 8881)
    except Exception:
        return 8880, 8881


def save_ports(ui: int, px: int) -> None:
    cfg = APPDIR / "ayarlar.json"
    try:
        c = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    except Exception:
        c = {}
    c["ui_port"], c["proxy_port"] = ui, px
    cfg.write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")


def set_api(ui: int) -> None:
    global API
    API = f"http://127.0.0.1:{ui}"


def port_free(port: int) -> bool:
    """Port boş mu? (başka program kullanıyorsa ya da Windows ayırmışsa False)"""
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def bridge_up() -> bool:
    """8880'de gerçekten bizim köprü mü cevap veriyor (başka bir program değil)?"""
    try:
        return "uptime" in api("/api/status", timeout=2)
    except Exception:
        return False


def port_owner(port: int) -> str | None:
    """127.0.0.1:port'u dinleyen programın adı (yoksa None)."""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() in ("LISTENING", "DINLEME", "DİNLEME") and parts[1].endswith(f":{port}"):
                pid = parts[4]
                tl = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                    timeout=10, creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
                return tl.split('","')[0].strip('"') if tl.startswith('"') else f"PID {pid}"
    except Exception:
        pass
    return None


def _log_since(offset: int) -> str:
    try:
        with open(APPDIR / "kopru.log", "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _ps(cmd: str, timeout: float = 15) -> str:
    try:
        return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True,
                              text=True, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
    except Exception:
        return ""


def antivirus_names() -> str:
    """Kurulu antivirüsler (Windows Güvenlik Merkezi'nden, yönetici gerekmez). Defender dışındakiler öne."""
    names = [n for n in _ps("(Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct).displayName").splitlines() if n.strip()]
    other = [n for n in names if "defender" not in n.lower()]
    return ", ".join(other or names)


def write_report(err: str) -> Path | None:
    """Kurulum olmazsa masaüstüne neden olduğunu anlatan bir dosya bırak; arkadaş onu gönderir."""
    try:
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)  # masaüstü
        out = Path(buf.value or os.path.join(os.environ["USERPROFILE"], "Desktop")) / "RaiEdition-kurulum-hata.txt"
        import platform
        import winreg
        proxy = []
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
                for v in ("ProxyEnable", "ProxyServer", "AutoConfigURL"):
                    try:
                        proxy.append(f"{v}={winreg.QueryValueEx(k, v)[0]}")
                    except OSError:
                        pass
        except OSError:
            pass
        net = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout
        ports = [l.strip() for l in net.splitlines() if ":8880 " in l or ":8881 " in l]
        excl = subprocess.run(["netsh", "int", "ipv4", "show", "excludedportrange", "protocol=tcp"], capture_output=True,
                              text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
        try:
            log = (APPDIR / "kopru.log").read_text(encoding="utf-8", errors="ignore").splitlines()[-40:]
        except OSError:
            log = ["(kopru.log yok: köprü hiç başlamamış)"]
        alive = [l for l in subprocess.run(["tasklist", "/FI", "IMAGENAME eq RaiEdition.exe"], capture_output=True, text=True,
                                           timeout=10, creationflags=subprocess.CREATE_NO_WINDOW).stdout.splitlines() if "RaiEdition" in l]
        out.write_text("\n".join([
            f"RaiEdition kurulum {VERSION} · {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Hata: {err}",
            f"Windows: {platform.platform()}",
            f"Antivirüs: {antivirus_names() or '?'}",
            f"Proxy: {', '.join(proxy) or 'yok'}",
            f"Kurulum klasörü: {APPDIR}",
            "", "Çalışan RaiEdition süreçleri:", *(alive or ["(yok)"]),
            "", "8880/8881 portları:", *(ports or ["(kimse dinlemiyor)"]),
            "", "Windows'un ayırdığı port aralıkları:", excl or "?",
            "", "kopru.log (son 40 satır):", *log,
        ]), encoding="utf-8")
        return out
    except Exception:
        return None


def log_tail() -> str:
    """Köprü açılamadıysa nedenini kendi günlüğünden bul."""
    try:
        lines = (APPDIR / "kopru.log").read_text(encoding="utf-8", errors="ignore").splitlines()
        bad = [l for l in lines[-40:] if "WARNING" in l or "ERROR" in l or "Traceback" in l]
        return (bad or lines[-1:] or [""])[-1].split(" ", 3)[-1][:70]
    except OSError:
        return ""


def discord_installed() -> bool:
    return any((Path(os.environ["LOCALAPPDATA"]) / "Discord").glob("app-*/Discord.exe"))


def roblox_installed() -> bool:
    roots = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Roblox" / "Versions",
             Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Roblox" / "Versions",
             Path(os.environ["LOCALAPPDATA"]) / "Roblox" / "Versions"]
    return any(r.exists() and any(r.glob("*/RobloxPlayerBeta.exe")) for r in roots)


# ---------------------------------------------------------------- pencere
class Kurulum:
    STEPS = ["DOSYALAR", "WEBVIEW2", "DNS", "YÖNTEM", "UYGULAMALAR", "KISAYOLLAR"]

    def __init__(self, update: bool) -> None:
        self.update = update
        self.st = {"i": -1, "text": "Hazırlanıyor", "sub": "", "pct": 0.0, "creep": None, "done": False,
                   "error": None, "result": ""}
        self.shown_pct = 0.0
        self.t0 = time.perf_counter()

    # ------------------------------------------------------------ kurulum adımları (arka iş parçacığı)
    def step(self, i: int, text: str, sub: str = "") -> None:
        self.st.update(i=i, text=text, sub=sub, creep=None)

    def pct(self, v: float) -> None:
        self.st["pct"] = max(self.st["pct"], v)
        self.st["creep"] = None

    def creep(self, a: float, b: float, secs: float) -> None:
        """Uzun bir bekleyişte bar dursun istemiyoruz: hedefe yavaşça yaklaşır, iş bitince gerçek değere atlar."""
        self.st["creep"] = (a, b, secs, time.perf_counter())

    def work(self) -> None:
        try:
            self.run_id = getattr(self, "run_id", 0) + 1
            time.sleep(0.3 if getattr(self, "retrying", False) else 2.5)  # ilk seferde imza çizilsin
            # 1 · dosyalar
            self.step(0, "Köprü güncelleniyor" if self.update else "Köprü dosyaları açılıyor")
            stop_installed()
            pay = RES / "payload.zip"
            with zipfile.ZipFile(pay) as z:
                items = [i for i in z.infolist() if not i.is_dir()]
                total = sum(i.file_size for i in items) or 1
                done = 0
                self.st["sub"] = f"{total / 1048576:.0f} MB"
                for it in items:
                    dst = APPDIR / it.filename
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(dst.name + ".yeni")
                    with z.open(it) as src, open(tmp, "wb") as out:
                        while chunk := src.read(262144):
                            out.write(chunk)
                            done += len(chunk)
                            self.pct(14 * done / total)
                    for _ in range(10):
                        try:
                            os.replace(tmp, dst)
                            break
                        except PermissionError:
                            time.sleep(0.5)
                    else:
                        raise RuntimeError(f"{it.filename} yazılamadı (dosya kullanımda)")
            cfg = APPDIR / "ayarlar.json"
            try:
                conf = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
            except Exception:
                conf = {}
            conf.setdefault("py_hook", False)  # arkadaşın bilgisayarı: Python ayarına dokunma
            conf["brand"] = BRAND               # panelde ve mini göstergede de aynı imza
            cfg.write_text(json.dumps(conf, indent=2, ensure_ascii=False), encoding="utf-8")
            self.pct(14)

            # 2 · WebView2
            self.step(1, "Panel motoru kontrol ediliyor", "WebView2")
            time.sleep(0.35)
            pv = webview2_version()
            if pv:
                self.st["sub"] = "WebView2 hazır"
                self.pct(28)
            else:
                self.step(1, "WebView2 indiriliyor", "Microsoft")
                setup = Path(os.environ["TEMP"]) / "MicrosoftEdgeWebview2Setup.exe"
                with urllib.request.urlopen(WV2_URL, timeout=30) as r, open(setup, "wb") as out:
                    size = int(r.headers.get("Content-Length") or 0) or 1_800_000
                    got = 0
                    while chunk := r.read(65536):
                        out.write(chunk)
                        got += len(chunk)
                        self.st["sub"] = f"Microsoft · {got / 1048576:.1f} / {size / 1048576:.1f} MB"
                        self.pct(14 + 12 * min(1, got / size))
                self.step(1, "WebView2 kuruluyor", "birkaç saniye")
                self.creep(26, 37, 40)
                subprocess.run([str(setup), "/silent", "/install"], timeout=600, creationflags=subprocess.CREATE_NO_WINDOW)
                self.st["sub"] = "kuruldu" if webview2_version() else "kurulamadı · panel Edge'de açılır"
                self.pct(38)

            # 3 · köprü + şifreli DNS
            self.step(2, "Köprü başlatılıyor")
            base = self.st["pct"]
            set_api(read_ports()[0])
            if not bridge_up():
                # otomatik düzeltme 1: portlar doluysa (başka program ya da Windows ayırmış) boş bir çifte geç
                ui, px = read_ports()
                if not (port_free(ui) and port_free(px)):
                    owner = port_owner(ui) or port_owner(px) or "Windows"
                    pair = next(((a, a + 1) for a in (8880, 18880, 28880, 38880, 48880, 58880)
                                 if port_free(a) and port_free(a + 1)), None)
                    if not pair:
                        raise RuntimeError("boş port bulunamadı")
                    save_ports(*pair)
                    set_api(pair[0])
                    self.st["sub"] = f"{ui} dolu ({owner}) · {pair[0]} kullanılıyor"
                    time.sleep(1.2)
                self.creep(base, base + 6, 40)
                for attempt in (1, 2):  # otomatik düzeltme 2: cevap vermezse kapatıp bir kez daha aç
                    log_size = (APPDIR / "kopru.log").stat().st_size if (APPDIR / "kopru.log").exists() else 0
                    proc = subprocess.Popen([str(EXE), "--kurulum"], cwd=str(APPDIR), creationflags=subprocess.DETACHED_PROCESS)
                    t1, up = time.time(), False
                    while time.time() - t1 < 75:
                        if bridge_up():
                            up = True
                            break
                        waited = time.time() - t1
                        if waited > 5:  # bazı antivirüsler bilinmeyen exe'yi önce kendi kum havuzunda dener
                            self.st["sub"] = f"{int(waited)} sn · antivirüs kontrol ediyor olabilir" + (" · 2. deneme" if attempt == 2 else "")
                        if proc.poll() is not None:
                            break
                        time.sleep(0.5)
                    if up:
                        break
                    if attempt == 1:
                        self.st["sub"] = "cevap yok · köprü yeniden başlatılıyor"
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
                        stop_installed()
                        time.sleep(1.5)
                        continue
                    started = "köprü başladı" in _log_since(log_size)
                    av = antivirus_names()
                    exited = proc.poll() is not None
                    if exited and not started:
                        why = log_tail()
                        raise RuntimeError("köprü kapandı · " + (why or f"{av or 'antivirüs'} engellemiş olabilir"))
                    hint = f"{av} engelliyor olabilir" if av else "antivirüs engelliyor olabilir"
                    raise RuntimeError(("köprü açıldı ama cevap vermiyor · " if started else "köprü açılamadı · ") + hint +
                                       " · antivirüs ayarlarında %LOCALAPPDATA%\\RaiEdition klasörünü istisnalara ekle, sonra TEKRAR DENE")
                self.st["sub"] = ""
            self.step(2, "Şifreli DNS deneniyor", "1.1.1.1 · 8.8.8.8")
            dns = None
            for url in ("https://1.1.1.1/dns-query?name=discord.com&type=A", "https://8.8.8.8/resolve?name=discord.com&type=A"):
                t = time.perf_counter()
                try:
                    req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
                    if json.loads(NOPROXY.open(req, timeout=6).read()).get("Answer"):
                        dns = f"{url[8:15].rstrip('/')} · {round((time.perf_counter() - t) * 1000)} ms"
                        break
                except Exception:
                    continue
            self.st["sub"] = dns or "ulaşılamadı · internet?"
            self.pct(46)
            time.sleep(0.3)

            # 4 · yöntem
            self.step(3, "En iyi yöntem aranıyor", "5 yöntem")
            self.creep(46, 75, 8)
            best, ms = None, None
            try:
                r = api("/api/strategies/scan", {"pick": True}, timeout=60)
                good = [i for i in r.get("items", []) if i["ok"]]
                if good:
                    b = min(good, key=lambda i: i["ms"] or 9e9)
                    best, ms = b["name"], b["ms"]
                self.st["sub"] = f"{best} · {ms} ms" if best else "hiçbiri geçmedi"
            except Exception:
                self.st["sub"] = "denenemedi"
            self.pct(78)
            time.sleep(0.4)

            # 5 · uygulamalar
            self.step(4, "Discord ve Roblox bulunuyor")
            time.sleep(0.3)
            dc, rb = discord_installed(), roblox_installed()
            self.st["sub"] = f"Discord {'✓' if dc else 'yok'} · Roblox {'✓' if rb else 'yok'}"
            self.pct(90)
            time.sleep(0.5)

            # 6 · kısayollar
            self.step(5, "Kısayollar ekleniyor", "Başlat · açılış")
            try:
                api("/api/autostart", {"on": True}, timeout=10)
            except Exception:
                pass
            lnk = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "RaiEdition Köprü.lnk"
            for _ in range(20):
                if lnk.exists():
                    break
                time.sleep(0.25)
            self.pct(100)
            (APPDIR / "surum.txt").write_text(VERSION, encoding="utf-8")
            time.sleep(0.6)
            if best:
                apps = " ve ".join([n for n, ok in (("Discord", dc), ("Roblox", rb)) if ok] or ["Discord"])
                self.st["result"] = f"{apps} köprüden geçiyor · {best} · {ms} ms"
            else:
                self.st["result"] = "Köprü kuruldu · Discord'a şu an ulaşılamadı, panelden tekrar dene"
            self.st["done"] = True
        except Exception as e:
            err = str(e) or type(e).__name__
            mine = getattr(self, "run_id", 0)
            self.st["error"] = err + " · rapor hazırlanıyor…"
            rep = write_report(err)
            if mine == getattr(self, "run_id", 0):  # bu arada TEKRAR DENE'ye basıldıysa eski hatayı geri getirme
                self.st["error"] = err + (f" · ayrıntı: masaüstünde {rep.name}" if rep else "")
            self.err_text_changed = True

    # ------------------------------------------------------------ arayüz
    def run(self) -> None:
        import tkinter as tk
        import tkinter.font as tkfont
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        try:
            self.S = u32.GetDpiForSystem() / 96
        except Exception:
            self.S = 1.0
        font_file = RES / "GreatVibes-Regular.ttf"
        if font_file.exists():
            ctypes.windll.gdi32.AddFontResourceExW(str(font_file), 0x10, 0)  # FR_PRIVATE: sadece bu program görür
        self.tk = tk
        root = self.root = tk.Tk()
        root.withdraw()
        root.title("RaiEdition Kurulum")
        root.overrideredirect(True)
        root.configure(bg=KEY)
        root.attributes("-transparentcolor", KEY)
        root.attributes("-alpha", 0.0)
        try:
            root.iconbitmap(str(RES / "rai.ico"))
        except Exception:
            pass
        sig_family = "Great Vibes" if "Great Vibes" in tkfont.families(root) else "Segoe Script"
        p = self.p
        W, H = p(W0), p(H0)
        self.W, self.H = W, H
        l, t, r, b = self._work_area()
        self.x0, self.y0 = l + (r - l - W) // 2, t + (b - t - H) // 2
        root.geometry(f"{W}x{H}+{self.x0}+{self.y0 + p(18)}")
        c = self.c = tk.Canvas(root, width=W, height=H, bg=KEY, highlightthickness=0, bd=0)
        c.pack()
        self.f_sig = (sig_family, -p(64))
        self.f_word = ("Segoe UI", -p(10), "bold")
        self.f_step = ("Segoe UI", -p(13), "bold")
        self.f_mono = ("Consolas", -p(11.5))
        self.f_pct = ("Consolas", -p(13), "bold")
        self.f_dot = ("Segoe UI", -p(9), "bold")
        self.f_big = ("Segoe UI Black", -p(30))
        self.f_btn = ("Segoe UI", -p(10.5), "bold")
        self.tkfont = tkfont
        self._build()
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._drag)
        c.bind("<ButtonRelease-1>", self._release)
        c.bind("<Motion>", self._hover)
        root.bind("<Escape>", lambda e: self._close())
        root.deiconify()
        root.after(10, self._taskbar)
        threading.Thread(target=self.work, daemon=True).start()
        root.after(16, self._frame)
        root.mainloop()

    def p(self, v: float) -> int:
        return int(round(v * self.S))

    @staticmethod
    def _work_area():
        r = wt.RECT()
        u32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)
        return r.left, r.top, r.right, r.bottom

    def _taskbar(self) -> None:
        """Çerçevesiz pencere görev çubuğunda da görünsün (simgesiyle)."""
        h = u32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
        ex = u32.GetWindowLongW(h, -20)
        u32.SetWindowLongW(h, -20, (ex & ~0x80) | 0x40000)  # TOOLWINDOW kapalı, APPWINDOW açık
        self.root.withdraw()
        self.root.after(10, self.root.deiconify)
        self.hwnd = h

    def _rrect(self, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
               x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.c.create_polygon(pts, smooth=True, **kw)

    def _build(self) -> None:
        c, p, W, H = self.c, self.p, self.W, self.H
        R = p(20)
        self._rrect(0, 0, W - 1, H - 1, R, fill="#2a2a2f", outline="")
        self._rrect(1, 1, W - 2, H - 2, R - 1, fill=BG, outline="")
        # üstte yumuşak ışık: iç içe koyulaşan elipsler (imzanın üstünde biter)
        for i, col in enumerate(("#08080a", "#0a0a0c", "#0c0c0e", "#0e0e10")):
            k = 1 - i * 0.2
            c.create_oval(W / 2 - p(260) * k, -p(150) * k - p(40), W / 2 + p(260) * k, p(40) * k + p(8), fill=col, outline="")
        # köşeleri yeniden saydam yap (ışık köşelere taşmasın)
        for sx, x in ((1, 0), (-1, W)):
            pts = [x, 0, x + sx * R, 0]
            for a in range(0, 91, 10):
                rad = math.radians(a)
                pts += [x + sx * (R - R * math.sin(rad)), R - R * math.cos(rad)]
            pts += [x, R]
            c.create_polygon(pts, fill=KEY, outline="")
        c.create_line(R, 1, W - R, 1, fill="#2a2a2f")
        # toz
        self.dust = []
        for _ in range(28):
            x, y = random.uniform(p(24), W - p(24)), random.uniform(p(24), H - p(24))
            s = random.uniform(0.8, 2.0) * self.S
            item = c.create_oval(x, y, x + s, y + s, fill=mix(BG, TXT, random.uniform(.12, .4)), outline="")
            self.dust.append([item, x, y, s, random.uniform(.06, .25) * self.S, random.uniform(0, 6.3)])
        # kapat
        c.create_text(W - p(24), p(24), text="✕", font=("Segoe UI", -p(11)), fill=FAINT, tags=("x", "xt"))
        c.create_rectangle(W - p(38), p(10), W - p(10), p(38), outline="", fill="", tags=("x",))
        # imza: hale katmanları + metin + soldan sağa açılan perde
        sy = p(96)
        self.sig_items = []
        for rad, col in ((p(4), HALO2), (p(2), HALO)):
            for a in range(0, 360, 45):
                dx, dy = rad * math.cos(math.radians(a)), rad * math.sin(math.radians(a))
                self.sig_items.append((c.create_text(W / 2 + dx, sy + dy, text=BRAND, font=self.f_sig, fill=BG), col))
        self.sig = c.create_text(W / 2, sy, text=BRAND, font=self.f_sig, fill=BG)
        bb = c.bbox(self.sig)
        self.sig_bb = bb
        self.cover = c.create_rectangle(bb[0] - p(8), bb[1] - p(8), bb[2] + p(8), bb[3] + p(8), fill=BG, outline="")
        self.pen = c.create_oval(0, 0, 0, 0, fill=TXT, outline="", state="hidden")
        self.pen_halo = c.create_oval(0, 0, 0, 0, fill=HALO, outline="", state="hidden")
        c.tag_lower(self.pen_halo, self.pen)
        word = "GÜNCELLENİYOR" if self.update else "KURULUM"
        fw = self.tkfont.Font(font=self.f_word)
        gap = p(6)
        widths = [fw.measure(ch) for ch in word]
        tot = sum(widths) + gap * (len(word) - 1)
        x = W / 2 - tot / 2
        self.word = []
        for ch, w in zip(word, widths):
            # büyük harfli imzalar (ör. SYCES) daha uzun iner: yazıyı imzanın altına it
            wy = p(140) if BRAND == "RaiEdition" else p(152)
            self.word.append(c.create_text(x, wy, text=ch, font=self.f_word, fill=BG, anchor="w"))
            x += w + gap
        # ilerleme bölümü
        L, Rr = p(46), W - p(46)
        self.L, self.Rr = L, Rr
        ry = p(240)
        self.spin = c.create_arc(L, ry - p(6.5), L + p(13), ry + p(6.5), start=90, extent=100, style="arc", outline=BG, width=max(1, p(1.6)))
        self.spin_bg = c.create_oval(L, ry - p(6.5), L + p(13), ry + p(6.5), outline=BG, width=max(1, p(1.2)))
        c.tag_lower(self.spin_bg, self.spin)
        self.stext = c.create_text(L + p(22), ry, text="", font=self.f_step, fill=BG, anchor="w")
        self.ssub = c.create_text(L + p(22), ry, text="", font=self.f_mono, fill=BG, anchor="w")
        self.spct = c.create_text(Rr, ry, text="0%", font=self.f_pct, fill=BG, anchor="e")
        ty = p(262)
        self.ty = ty
        self.track = self._rrect(L, ty, Rr, ty + p(6), p(3), fill=BG, outline="")
        self.fill_glow = self._rrect(L, ty - p(2), L + 1, ty + p(8), p(5), fill=BG, outline="", state="hidden")
        self.fill = self._rrect(L, ty, L + 1, ty + p(6), p(3), fill=BG, outline="", state="hidden")
        self.sheen = c.create_rectangle(L, ty + p(1), L, ty + p(5), fill="#f4f4f6", outline="", state="hidden")
        self.dots = []
        fd = self.tkfont.Font(font=self.f_dot)
        n = len(self.STEPS)
        widths = [fd.measure(name) + p(11) for name in self.STEPS]
        gap = (Rr - L - sum(widths)) / (n - 1)  # etiketler arası eşit boşluk: üst üste binmez
        x1 = L
        for i, name in enumerate(self.STEPS):
            if i:
                x1 += widths[i - 1] + gap
            dot = c.create_oval(x1, p(287), x1 + p(6), p(293), fill=BG, outline="")
            txt = c.create_text(x1 + p(11), p(290), text=name, font=self.f_dot, fill=BG, anchor="w")
            self.dots.append((dot, txt))
        self.foot = c.create_text(L, p(316), text=f"v{VERSION} · sürücüsüz · VPN'siz · sadece bu bilgisayar", font=("Consolas", -p(10)), fill=BG, anchor="w")
        # bitiş ekranı (gizli başlar)
        cx, cy = W / 2, p(120)
        self.ring = c.create_arc(cx - p(34), cy - p(34), cx + p(34), cy + p(34), start=90, extent=0, style="arc", outline=TXT, width=p(2.4), state="hidden")
        self.ring_halo = c.create_arc(cx - p(34), cy - p(34), cx + p(34), cy + p(34), start=90, extent=0, style="arc", outline=HALO, width=p(6), state="hidden")
        c.tag_lower(self.ring_halo, self.ring)
        self.check = c.create_line(cx - p(13), cy + p(1), cx - p(13), cy + p(1), fill=TXT, width=p(3), capstyle="round", joinstyle="round", state="hidden")
        self.check_pts = [(cx - p(13), cy + p(1)), (cx - p(4), cy + p(10)), (cx + p(13), cy - p(9))]
        self.big = c.create_text(cx, p(190), text="Hazır", font=self.f_big, fill=BG, state="hidden")
        self.res = c.create_text(cx, p(222), text="", font=("Segoe UI", -p(12), "bold"), fill=BG, state="hidden", width=W - p(80), justify="center")
        bx1, bx2, by1, by2 = cx - p(66), cx + p(66), p(250), p(288)
        self.btn_box = (bx1, by1, bx2, by2)
        self.btn = self._rrect(bx1, by1, bx2, by2, p(12), fill=BG, outline="", state="hidden", tags=("btn",))
        self.btn_t = c.create_text(cx, (by1 + by2) / 2, text="PANELİ AÇ", font=self.f_btn, fill=BG, state="hidden", tags=("btn",))
        # hata olunca yüzdenin yerine çıkan "TEKRAR DENE" düğmesi
        rx2, ry1, ry2 = self.Rr, p(227), p(253)
        self.rbtn = self._rrect(rx2 - p(112), ry1, rx2, ry2, p(9), fill=TXT, outline="", state="hidden", tags=("retry",))
        self.rbtn_t = c.create_text(rx2 - p(56), (ry1 + ry2) / 2, text="TEKRAR DENE", font=self.f_btn, fill="#050506", state="hidden", tags=("retry",))

    # ------------------------------------------------------------ çizim döngüsü
    def _frame(self) -> None:
        c, p, now = self.c, self.p, time.perf_counter() - self.t0
        st = self.st
        # pencere: yumuşak giriş
        if now < 1.0:
            k = ease(now / 0.9)
            self.root.attributes("-alpha", 0.98 * k)
            self.root.geometry(f"+{self.x0}+{int(self.y0 + p(18) * (1 - k))}")
        # toz
        for d in self.dust:
            item, x, y, s, v, ph = d
            d[2] = y = y - v
            if y < p(22):
                d[2] = y = self.H - p(22)
                d[1] = x = random.uniform(p(24), self.W - p(24))
            xo = math.sin(now / 3 + ph) * p(3)
            c.coords(item, x + xo, y, x + xo + s, y + s)
        # imza: perde soldan sağa (1.8 sn), sonra parlama
        bb = self.sig_bb
        wipe = ease((now - 0.25) / 1.8) if now > 0.25 else 0
        if not st["done"]:
            xw = bb[0] + (bb[2] - bb[0] + self.p(16)) * wipe
            c.coords(self.cover, xw - self.p(8), bb[1] - self.p(8), bb[2] + self.p(8), bb[3] + self.p(8))
            fillk = ease((now - 1.5) / 0.9)
            c.itemconfig(self.sig, fill=mix("#6a6a70", TXT, fillk) if wipe > 0 else BG)
            for item, col in self.sig_items:
                c.itemconfig(item, fill=mix(BG, col, fillk))
            if 0 < wipe < 1:
                py = (bb[1] + bb[3]) / 2 + math.sin(now * 9) * self.p(9)
                c.itemconfig(self.pen, state="normal")
                c.itemconfig(self.pen_halo, state="normal")
                c.coords(self.pen, xw - p(2), py - p(2), xw + p(2), py + p(2))
                c.coords(self.pen_halo, xw - p(7), py - p(7), xw + p(7), py + p(7))
            else:
                c.itemconfig(self.pen, state="hidden")
                c.itemconfig(self.pen_halo, state="hidden")
            for i, item in enumerate(self.word):
                c.itemconfig(item, fill=mix(BG, DIM, ease((now - 1.5 - i * 0.08) / 0.7)))
        # ilerleme bölümü belirir
        pk = ease((now - 2.3) / 0.7) if not st["done"] else 1
        if st["creep"] and not st["done"]:
            a, b, secs, t1 = st["creep"]
            target = max(st["pct"], a + (b - a) * (1 - math.exp(-(time.perf_counter() - t1) / (secs / 3))))
        else:
            target = st["pct"]
        self.shown_pct += (target - self.shown_pct) * 0.12
        if not hasattr(self, "done_t"):
            self._paint_progress(pk, now)
        if st["error"] and not hasattr(self, "err_shown"):
            self.err_shown = True
            c.itemconfig(self.spct, state="hidden")
            c.itemconfig(self.rbtn, state="normal")
            c.itemconfig(self.rbtn_t, state="normal")
            for d in self.dots:  # uzun hata metnine yer aç
                for item in d:
                    c.itemconfig(item, state="hidden")
            c.itemconfig(self.foot, anchor="nw")
            c.coords(self.foot, self.L, self.p(281))
            c.itemconfig(self.stext, text="Kurulum tamamlanamadı", fill=BAD)
            c.itemconfig(self.ssub, text="")
            c.itemconfig(self.spin, outline=BAD, extent=359.0)
            # nedeni alt satırda, tam genişlikte; ekran görüntüsü atılınca sebep görünsün
            c.itemconfig(self.foot, fill=mix(BG, BAD, .85), width=self.Rr - self.L, font=("Segoe UI", -self.p(11), "bold"))
        if st["error"] and c.itemcget(self.foot, "text") != st["error"][:260]:  # rapor yazılınca dosya adı eklenir
            c.itemconfig(self.foot, text=st["error"][:260])
        if st["done"] and abs(self.shown_pct - 100) < 0.6:
            self._paint_done(now)
        self.root.after(16, self._frame)

    def _paint_progress(self, pk: float, now: float) -> None:
        c, p, st = self.c, self.p, self.st
        if st["error"]:
            return
        # adım metni (değişince kısa bir geçiş)
        txt = st["text"]
        if getattr(self, "cur_text", None) != txt:
            self.cur_text, self.text_t = txt, now
        tk_ = ease((now - self.text_t) / 0.35)
        c.itemconfig(self.stext, text=txt, fill=mix(BG, TXT, pk * tk_))
        c.coords(self.stext, self.L + p(22), p(240) + p(5) * (1 - tk_))
        tw = self.tkfont.Font(font=self.f_step).measure(txt)
        c.itemconfig(self.ssub, text=st["sub"], fill=mix(BG, FAINT, pk * tk_))
        c.coords(self.ssub, self.L + p(30) + tw, p(240) + p(1))
        c.itemconfig(self.spct, text=f"{round(self.shown_pct)}%", fill=mix(BG, TXT, pk))
        finished = st["done"]
        c.itemconfig(self.spin_bg, outline=mix(BG, OK if finished else "#2e2e33", pk))
        c.itemconfig(self.spin, outline=mix(BG, OK if finished else TXT, pk), start=90 - now * 400 % 360,
                     extent=359.0 if finished else 100)
        c.itemconfig(self.track, fill=mix(BG, "#141417", pk))
        x2 = self.L + (self.Rr - self.L) * self.shown_pct / 100
        ty = self.ty
        if x2 - self.L > p(6) and pk > 0:
            for item in (self.fill, self.fill_glow, self.sheen):
                c.itemconfig(item, state="normal")
            self._recoords(self.fill, self.L, ty, x2, ty + p(6), p(3))
            self._recoords(self.fill_glow, self.L - p(1), ty - p(2), x2 + p(2), ty + p(8), p(5))
            c.itemconfig(self.fill, fill=mix(BG, TXT, pk))
            c.itemconfig(self.fill_glow, fill=mix(BG, "#3b3b41", pk))
            span = x2 - self.L
            sx = self.L + ((now * 0.6) % 1.4 - 0.2) * span
            c.coords(self.sheen, max(self.L + p(2), sx), ty + p(1), min(x2 - p(2), sx + p(36)), ty + p(5))
            c.itemconfig(self.sheen, state="normal" if self.L + p(2) < sx + p(36) and sx < x2 - p(2) else "hidden")
        for i, (dot, txt_) in enumerate(self.dots):
            if i < st["i"] or (finished and i <= st["i"]):
                col, tcol = OK, DIM
            elif i == st["i"]:
                col, tcol = TXT, DIM
            else:
                col, tcol = "#26262b", FAINT
            c.itemconfig(dot, fill=mix(BG, col, pk))
            c.itemconfig(txt_, fill=mix(BG, tcol, pk))
        c.itemconfig(self.foot, fill=mix(BG, FAINT, pk))

    def _recoords(self, item, x1, y1, x2, y2, r) -> None:
        r = min(r, (x2 - x1) / 2)
        self.c.coords(item, x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
                      x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1)

    def _paint_done(self, now: float) -> None:
        c, p = self.c, self.p
        if not hasattr(self, "done_t"):
            self.done_t = now
            c.itemconfig(self.res, text=self.st["result"])
            for item in (self.ring, self.ring_halo, self.check, self.big, self.res, self.btn, self.btn_t):
                c.itemconfig(item, state="normal")
        t = now - self.done_t
        out = 1 - ease(t / 0.5)  # imza ve ilerleme bölümü söner, yerine tik gelir
        if out > 0:
            c.itemconfig(self.sig, fill=mix(BG, TXT, out))
            for item, col in self.sig_items:
                c.itemconfig(item, fill=mix(BG, col, out))
            for item in self.word:
                c.itemconfig(item, fill=mix(BG, DIM, out))
            self._paint_progress(out, now)
        elif not hasattr(self, "faded"):
            self.faded = True
            for item in [self.sig, self.cover, self.sheen, self.pen, self.pen_halo, self.stext, self.ssub, self.spct,
                         self.track, self.fill, self.fill_glow, self.foot, self.spin, self.spin_bg] + \
                        [i for i, _ in self.sig_items] + self.word + [x for d in self.dots for x in d]:
                c.itemconfig(item, state="hidden")
        ring = ease((t - 0.3) / 1.0)
        c.itemconfig(self.ring, extent=-359.0 * ring)
        c.itemconfig(self.ring_halo, extent=-359.0 * ring, outline=mix(BG, HALO, ring))
        ck = ease((t - 1.0) / 0.6)
        (ax, ay), (bx, by), (cx, cy) = self.check_pts
        if ck <= 0:
            c.itemconfig(self.check, state="hidden")
        else:
            c.itemconfig(self.check, state="normal")
            if ck < 0.4:
                f = ck / 0.4
                c.coords(self.check, ax, ay, ax + (bx - ax) * f, ay + (by - ay) * f)
            else:
                f = (ck - 0.4) / 0.6
                c.coords(self.check, ax, ay, bx, by, bx + (cx - bx) * f, by + (cy - by) * f)
        tk_ = ease((t - 0.9) / 0.7)
        c.itemconfig(self.big, fill=mix(BG, TXT, tk_))
        c.coords(self.big, self.W / 2, p(190) + p(8) * (1 - tk_))
        c.itemconfig(self.res, fill=mix(BG, DIM, ease((t - 1.1) / 0.7)))
        bk = ease((t - 1.3) / 0.7)
        hover = getattr(self, "btn_hover", False)
        c.itemconfig(self.btn, fill=mix(BG, "#e6e6ea" if hover else TXT, bk))
        c.itemconfig(self.btn_t, fill=mix(BG, "#050506", bk) if bk > .5 else mix(BG, TXT, bk))

    # ------------------------------------------------------------ etkileşim
    def _hit(self, e, tag: str) -> bool:
        return any(tag in self.c.gettags(i) for i in self.c.find_overlapping(e.x, e.y, e.x, e.y))

    def _press(self, e) -> None:
        self.drag = (e.x_root, e.y_root, self.root.winfo_x(), self.root.winfo_y(), False)

    def _drag(self, e) -> None:
        x, y, wx, wy, _ = self.drag
        dx, dy = e.x_root - x, e.y_root - y
        if abs(dx) + abs(dy) > 3:
            self.drag = (x, y, wx, wy, True)
            self.x0, self.y0 = wx + dx, wy + dy - 0  # çizim döngüsü konumu buradan alır
            self.root.geometry(f"+{self.x0}+{self.y0}")

    def _release(self, e) -> None:
        moved = getattr(self, "drag", (0, 0, 0, 0, False))[4]
        if moved:
            return
        if self._hit(e, "x"):
            self._close()
        elif self._hit(e, "btn") and hasattr(self, "done_t"):
            self._open_panel()
        elif self._hit(e, "retry") and hasattr(self, "err_shown"):
            self._retry()

    def _retry(self) -> None:
        """Hata ekranından baştan dene (antivirüse istisna ekledikten sonra ya da port boşalınca)."""
        c = self.c
        del self.err_shown
        self.retrying = True
        self.st.update(i=-1, text="Yeniden deneniyor", sub="", pct=0.0, creep=None, done=False, error=None, result="")
        self.shown_pct = 0.0
        self.cur_text = None
        for item in (self.rbtn, self.rbtn_t):
            c.itemconfig(item, state="hidden")
        c.itemconfig(self.spct, state="normal")
        c.itemconfig(self.foot, text=f"v{VERSION} · sürücüsüz · VPN'siz · sadece bu bilgisayar", width=0,
                     font=("Consolas", -self.p(10)), anchor="w")
        c.coords(self.foot, self.L, self.p(316))
        for d in self.dots:
            for item in d:
                c.itemconfig(item, state="normal")
        threading.Thread(target=self.work, daemon=True).start()

    def _hover(self, e) -> None:
        over_btn = hasattr(self, "done_t") and self._hit(e, "btn")
        over_retry = hasattr(self, "err_shown") and self._hit(e, "retry")
        over_x = self._hit(e, "x")
        self.btn_hover = over_btn
        self.c.itemconfig("xt", fill=TXT if over_x else FAINT)
        self.c.itemconfig(self.rbtn, fill="#e6e6ea" if over_retry else TXT)
        self.c.configure(cursor="hand2" if over_btn or over_retry or over_x else "")

    def _open_panel(self) -> None:
        try:
            subprocess.Popen([str(EXE)], cwd=str(APPDIR), creationflags=subprocess.DETACHED_PROCESS)
        except OSError:
            pass
        self.root.after(700, self._close)

    def _close(self) -> None:
        try:
            self.root.destroy()
        finally:
            os._exit(0)


def main() -> None:
    have = installed_version()
    if have == VERSION and "--yeniden" not in sys.argv:
        # zaten kurulu: pencere yok, kurulu köprüyü aç (çalışıyorsa sadece paneli açar)
        subprocess.Popen([str(EXE)], cwd=str(APPDIR), creationflags=subprocess.DETACHED_PROCESS)
        return
    APPDIR.mkdir(parents=True, exist_ok=True)
    Kurulum(update=have is not None).run()


if __name__ == "__main__":
    main()
