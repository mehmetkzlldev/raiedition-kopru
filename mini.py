"""RaiEdition mini gösterge: köprünün kendi içinden açılan küçük, çerçevesiz durum penceresi.

Ayrı bir iş parçacığında tkinter ile çalışır; köprüyle yalnızca `bridge` sözlüğündeki
fonksiyonlar üzerinden konuşur. Ctrl+Alt+R ile açılıp kapanır, tam ekran bir uygulama
öndeyken kendini gizler. Yalnızca Python standart kütüphanesi kullanılır.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import queue
import threading
import time

KEY = "#010203"  # bu renk saydam: yuvarlak köşeler için
BG, LINE, TXT = "#0a0a0c", "#26262b", "#ffffff"
DIM, FAINT, HALO = "#8d8d93", "#4b4b52", "#2e2e33"
OK, BAD = "#8CFFC1", "#FF8A9B"
FULL = (300, 166)
PILL = (178, 38)
ALPHA = 0.96

u32 = ctypes.windll.user32


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def _dpi_scale() -> float:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        return u32.GetDpiForSystem() / 96
    except Exception:
        return 1.0


def _fullscreen_app(own: int) -> bool:
    """Öndeki pencere bütün ekranı kaplıyor mu (oyun, F11'li tarayıcı)? Masaüstü sayılmaz."""
    hwnd = u32.GetForegroundWindow()
    if not hwnd or hwnd == own:
        return False
    cls = ctypes.create_unicode_buffer(64)
    u32.GetClassNameW(hwnd, cls, 64)
    if cls.value in ("WorkerW", "Progman", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow"):
        return False
    # Görev çubuğu otomatik gizliyse büyütülmüş pencereler de ekranı kaplar: başlık çubuğu olan pencere oyun değildir.
    style = u32.GetWindowLongW(hwnd, -16)
    if u32.IsZoomed(hwnd) or (style & 0x00C00000) == 0x00C00000:
        return False
    r = wt.RECT()
    if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    u32.GetMonitorInfoW(u32.MonitorFromWindow(hwnd, 2), ctypes.byref(mi))
    m = mi.rcMonitor
    return r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom


def _work_area() -> tuple[int, int, int, int]:
    r = wt.RECT()
    u32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA
    return r.left, r.top, r.right, r.bottom


class Mini:
    def __init__(self, bridge: dict) -> None:
        self.b = bridge
        self.q: queue.Queue[str] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.visible = False

    # ------------------------------------------------------------------ köprü tarafı (thread-safe)
    def post(self, cmd) -> None:
        """cmd: "show" | "hide" | ("toast", {kind, title, body, actions})"""
        if self.thread is None or not self.thread.is_alive():
            if cmd == "hide":
                return
            self.thread = threading.Thread(target=self._run, name="mini", daemon=True)
            self.thread.start()
        self.q.put(cmd)

    def start_hotkey(self) -> None:
        def loop() -> None:
            # MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, 'R'
            if not u32.RegisterHotKey(None, 1, 0x0001 | 0x0002 | 0x4000, ord("R")):
                self.b["log"]("warn", "Ctrl+Alt+R kısayolu başka bir program tarafından kullanılıyor")
                return
            msg = wt.MSG()
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312:  # WM_HOTKEY
                    self.b["toggle"]()
        threading.Thread(target=loop, name="mini-hotkey", daemon=True).start()

    # ------------------------------------------------------------------ tkinter tarafı
    def _sig(self, px: float) -> tuple:
        """İmza fontu: panelle aynı Great Vibes (yüklenebildiyse), yoksa Windows'un Segoe Script'i."""
        if self.sig_family == "Great Vibes":
            return ("Great Vibes", -self.p(px * 1.35), "normal")
        return self.font("Segoe Script", px)

    def _run(self) -> None:
        import tkinter as tk
        import tkinter.font as tkfont
        fp = self.b.get("font_path", lambda: None)()
        if fp:
            ctypes.windll.gdi32.AddFontResourceExW(str(fp), 0x10, 0)  # FR_PRIVATE: sadece bu süreç görür

        self.S = _dpi_scale()
        self.tk = tk
        root = self.root = tk.Tk()
        root.withdraw()
        self.sig_family = "Great Vibes" if "Great Vibes" in tkfont.families(root) else "Segoe Script"
        root.overrideredirect(True)
        root.configure(bg=KEY)
        root.attributes("-topmost", True)
        root.attributes("-transparentcolor", KEY)
        root.attributes("-alpha", 0.0)
        self.cv = tk.Canvas(root, bg=KEY, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)

        self.small = self.b["small"]()
        self.want = False      # kullanıcı açık istiyor mu
        self.hidden_fs = False  # tam ekran yüzünden gizlendi mi
        self.drag: dict | None = None
        self.flash_until = 0.0
        self.hwnd = 0
        self.toasts: list[dict] = []  # sırada bekleyen bildirimler
        self.tw = None                # ekrandaki bildirim penceresi

        c = self.cv
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._motion)
        c.bind("<ButtonRelease-1>", self._release)
        c.bind("<Double-Button-1>", lambda e: self._hit(e) in (None, "pill") and self.b["open_panel"]())
        c.bind("<Button-3>", lambda e: self.b["hide"]())
        c.bind("<Motion>", self._hover)
        c.bind("<Leave>", lambda e: self._hover(None))

        self._build()
        root.after(50, self._poll)
        root.after(300, self._tick)
        root.mainloop()

    def p(self, v: float) -> int:
        return int(round(v * self.S))

    def font(self, family: str, px: float, weight: str = "bold") -> tuple:
        return (family, -self.p(px), weight)

    # ---------------------------------------------------------------- çizim
    def _rrect(self, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
               x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.cv.create_polygon(pts, smooth=True, **kw)

    def _glow_text(self, x, y, text, font, fill=TXT, anchor="w", tag=None):
        """Tk'de gölge yok: metni koyu bir haleyle iki kez çizip parlıyormuş gibi gösterir."""
        ids = []
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ids.append(self.cv.create_text(x + dx, y + dy, text=text, font=font, fill=HALO, anchor=anchor, tags=(tag, "halo") if tag else ("halo",)))
        ids.append(self.cv.create_text(x, y, text=text, font=font, fill=fill, anchor=anchor, tags=(tag,) if tag else ()))
        return ids

    def _build(self) -> None:
        c, p = self.cv, self.p
        c.delete("all")
        w, h = (PILL if self.small else FULL)
        W, H = p(w), p(h)
        self.root.geometry(f"{W}x{H}+{self._x()}+{self._y(H)}")
        self.W, self.H = W, H
        self._rrect(0, 0, W - 1, H - 1, p(19 if self.small else 16), fill=LINE, outline="")
        self._rrect(1, 1, W - 2, H - 2, p(18 if self.small else 15), fill=BG, outline="")
        if self.small:
            self._glow_text(p(14), H / 2 + p(1), self.b.get("brand", lambda: "R")()[:1], self._sig(17))
            c.create_oval(p(38), H / 2 - p(3.5), p(45), H / 2 + p(3.5), fill=OK, outline="", tags=("dot",))
            c.create_text(p(54), H / 2, text="DC —", font=self.font("Consolas", 12.5), fill=TXT, anchor="w", tags=("pdc",))
            c.create_text(p(112), H / 2, text="RB —", font=self.font("Consolas", 12.5), fill=DIM, anchor="w", tags=("prb",))
            c.create_rectangle(0, 0, W, H, outline="", fill="", tags=("pill",))
            return
        # başlık
        self._glow_text(p(16), p(27), self.b.get("brand", lambda: "RaiEdition")(), self._sig(21))
        c.create_oval(W - p(91), p(23), W - p(84), p(30), fill=OK, outline="", tags=("dot",))
        c.create_text(W - p(78), p(27), text="AKTİF", font=self.font("Segoe UI", 9.5, "bold"), fill=OK, anchor="w", tags=("state",))
        c.create_rectangle(W - p(36), p(15), W - p(12), p(39), outline="", fill=BG, tags=("min", "minbg"))
        c.create_text(W - p(24), p(27), text="—", font=self.font("Segoe UI", 11), fill=FAINT, tags=("min", "mintx"))
        # satırlar
        for i, (key, name) in enumerate((("dc", "DISCORD"), ("rb", "ROBLOX"))):
            y = p(68 + i * 32)
            c.create_text(p(18), y, text=name, font=self.font("Segoe UI", 12, "bold"), fill=TXT, anchor="w", tags=(key + "nm",))
            c.create_line(p(146), y, p(204), y, fill=HALO, width=p(3.5), smooth=True, capstyle="round", tags=(key + "sh",))
            c.create_line(p(146), y, p(204), y, fill=TXT, width=max(1, p(1.4)), smooth=True, capstyle="round", tags=(key + "sp",))
            c.create_text(W - p(36), y + p(1), text="—", font=self.font("Consolas", 15), fill=TXT, anchor="e", tags=(key + "ms",))
            c.create_text(W - p(18), y + p(2), text="ms", font=self.font("Segoe UI", 9.5, "bold"), fill=DIM, anchor="e", tags=(key + "u",))
        # düğmeler
        by1, by2 = p(124), p(152)
        self._rrect(p(14), by1, p(146), by2, p(10), fill=TXT, outline="", tags=("b1", "b1bg"))
        c.create_text(p(80), (by1 + by2) / 2, text="DISCORD'U YENİLE", font=self.font("Segoe UI", 9.5, "bold"), fill="#050506", tags=("b1", "b1tx"))
        self._rrect(p(154), by1, W - p(14), by2, p(10), fill=LINE, outline="", tags=("b2", "b2bd"))
        self._rrect(p(155), by1 + 1, W - p(15), by2 - 1, p(9), fill=BG, outline="", tags=("b2", "b2bg"))
        c.create_text((p(154) + W - p(14)) / 2, (by1 + by2) / 2, text="PANELİ AÇ", font=self.font("Segoe UI", 9.5, "bold"), fill=DIM, tags=("b2", "b2tx"))
        self._paint()

    # ---------------------------------------------------------------- konum
    def _pos(self):
        return getattr(self, "pos_override", None) or self.b["pos"]()

    def _x(self) -> int:
        pos = self._pos()
        l, t, r, b = _work_area()
        if pos:
            return max(l, min(int(pos[0]), r - self.p(PILL[0])))
        return r - self.p(FULL[0]) - self.p(16)

    def _y(self, H: int) -> int:
        pos = self._pos()
        l, t, r, b = _work_area()
        if pos:
            return max(t, min(int(pos[1]), b - H))
        return b - self.p(FULL[1]) - self.p(16)

    def _save(self) -> None:
        self.b["save_pos"](self.root.winfo_x(), self.root.winfo_y(), self.small)

    # ---------------------------------------------------------------- etkileşim
    def _hit(self, e) -> str | None:
        if e is None:
            return None
        for item in reversed(self.cv.find_overlapping(e.x, e.y, e.x, e.y)):
            for t in self.cv.gettags(item):
                if t in ("b1", "b2", "min", "pill"):
                    return t
        return None

    def _press(self, e) -> None:
        self.drag = {"x": e.x_root, "y": e.y_root, "wx": self.root.winfo_x(), "wy": self.root.winfo_y(), "moved": False}

    def _motion(self, e) -> None:
        d = self.drag
        if not d:
            return
        dx, dy = e.x_root - d["x"], e.y_root - d["y"]
        if abs(dx) + abs(dy) > 3:
            d["moved"] = True
        if d["moved"]:
            self.root.geometry(f"+{d['wx'] + dx}+{d['wy'] + dy}")

    def _release(self, e) -> None:
        d, self.drag = self.drag, None
        if d and d["moved"]:
            self.pos_override = [self.root.winfo_x(), self.root.winfo_y()]
            self._save()
            return
        hit = self._hit(e)
        if hit == "b1":
            self.flash_until = time.time() + 4
            self._paint()
            self.b["restart_discord"]()
        elif hit == "b2":
            self.b["open_panel"]()
        elif hit in ("min", "pill"):
            self._resize(not self.small)

    def _resize(self, small: bool) -> None:
        right = self.root.winfo_x() + self.W
        self.small = small
        w = self.p((PILL if small else FULL)[0])
        self.b["save_pos"](right - w, self.root.winfo_y(), small)
        self.pos_override = [right - w, self.root.winfo_y()]  # ayar köprü döngüsünde yazılıyor; beklemeden uygula
        self._build()
        self._fade(0.55)

    def _hover(self, e) -> None:
        if self.small:
            return
        hit = self._hit(e)
        c = self.cv
        c.itemconfig("b1bg", fill="#e9e9ee" if hit == "b1" else TXT)
        c.itemconfig("b2bd", fill="#5a5a61" if hit == "b2" else LINE)
        c.itemconfig("b2tx", fill=TXT if hit == "b2" else DIM)
        c.itemconfig("mintx", fill=TXT if hit == "min" else FAINT)
        c.itemconfig("minbg", fill="#18181c" if hit == "min" else BG)
        c.configure(cursor="hand2" if hit else "")

    # ---------------------------------------------------------------- görünürlük
    def _fade(self, start: float = 0.0) -> None:
        steps = 9

        def step(i: int) -> None:
            a = start + (ALPHA - start) * (1 - (1 - i / steps) ** 3)
            self.root.attributes("-alpha", a)
            if i < steps:
                self.root.after(16, step, i + 1)
        step(0)

    def _show(self) -> None:
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        if not self.hwnd:
            self.hwnd = u32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            ex = u32.GetWindowLongW(self.hwnd, -20)
            u32.SetWindowLongW(self.hwnd, -20, ex | 0x80 | 0x08000000)  # TOOLWINDOW | NOACTIVATE
        self.visible = True
        self._paint()
        self._fade()

    def _hide(self) -> None:
        self.root.withdraw()
        self.root.attributes("-alpha", 0.0)
        self.visible = False

    def _poll(self) -> None:
        try:
            while True:
                cmd = self.q.get_nowait()
                if isinstance(cmd, tuple) and cmd[0] == "toast":
                    self.toasts.append(cmd[1])
                    if self.tw is None:
                        self._next_toast()
                elif cmd == "show":
                    self.want = True
                    if not self.hidden_fs:
                        self._show()
                elif cmd == "hide":
                    self.want = False
                    self._hide()
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    def _tick(self) -> None:
        if self.want:
            fs = _fullscreen_app(self.hwnd)
            if fs and not self.hidden_fs:
                self.hidden_fs = True
                self._hide()
            elif not fs and self.hidden_fs:
                self.hidden_fs = False
                self._show()
            elif self.visible:
                self._paint()
        self.root.after(1000, self._tick)

    # ---------------------------------------------------------------- bildirim (RaiEdition tarzı)
    def _next_toast(self) -> None:
        while self.toasts:
            t = self.toasts.pop(0)
            if _fullscreen_app(self.hwnd):
                continue  # oyundayken çıkma; olay zaten Günlük'te
            self._toast(t)
            return

    def _toast(self, t: dict) -> None:
        tk, p = self.tk, self.p
        tw = self.tw = tk.Toplevel(self.root)
        tw.withdraw()
        tw.overrideredirect(True)
        tw.configure(bg=KEY)
        tw.attributes("-topmost", True)
        tw.attributes("-transparentcolor", KEY)
        tw.attributes("-alpha", 0.0)
        W = p(320)
        c = tk.Canvas(tw, bg=KEY, highlightthickness=0, bd=0, width=W, height=p(200))
        c.pack(fill="both", expand=True)
        col = {"ok": OK, "bad": BAD, "warn": "#FFD27C"}.get(t.get("kind"), TXT)
        # önce metinleri yerleştirip yüksekliği bul, sonra arka planı arkaya çiz
        items = []
        items += self._glow_text_on(c, p(16), p(22), self.b.get("brand", lambda: "RaiEdition")(), self._sig(15))
        items.append(c.create_text(W - p(16), p(22), text="şimdi", font=self.font("Consolas", 9), fill=FAINT, anchor="e"))
        items.append(c.create_oval(p(17), p(46), p(25), p(54), fill=col, outline=""))
        items.append(c.create_text(p(34), p(50), text=t.get("title", ""), font=self.font("Consolas", 11.5), fill=TXT,
                                   anchor="w", width=W - p(50)))
        body = c.create_text(p(34), p(62), text=t.get("body", ""), font=self.font("Segoe UI", 9.5, "bold"), fill=DIM,
                             anchor="nw", width=W - p(50))
        items.append(body)
        y = c.bbox(body)[3] + p(12)
        acts = t.get("actions") or []
        if acts:
            bw = (W - p(28) - p(8)) / 2
            for i, (label, aid) in enumerate(acts[:2]):
                x1 = p(14) + i * (bw + p(8))
                tag = f"a{i}"
                if i == 0:
                    items.append(self._rrect_on(c, x1, y, x1 + bw, y + p(28), p(10), fill=TXT, outline="", tags=(tag, tag + "bg")))
                    items.append(c.create_text(x1 + bw / 2, y + p(14), text=label, font=self.font("Segoe UI", 9.5, "bold"), fill="#050506", tags=(tag,)))
                else:
                    items.append(self._rrect_on(c, x1, y, x1 + bw, y + p(28), p(10), fill=LINE, outline="", tags=(tag, tag + "bd")))
                    items.append(self._rrect_on(c, x1 + 1, y + 1, x1 + bw - 1, y + p(28) - 1, p(9), fill=BG, outline="", tags=(tag,)))
                    items.append(c.create_text(x1 + bw / 2, y + p(14), text=label, font=self.font("Segoe UI", 9.5, "bold"), fill=DIM, tags=(tag, tag + "tx")))
                c.tag_bind(tag, "<ButtonRelease-1>", lambda e, a=aid: (self.b["action"](a), self._toast_close()))
            y += p(28) + p(14)
        else:
            y += p(4)
        H = int(y)
        c.configure(height=H)
        bd = self._rrect_on(c, 0, 0, W - 1, H - 1, p(16), fill="#33333a", outline="")
        bg = self._rrect_on(c, 1, 1, W - 2, H - 2, p(15), fill=BG, outline="")
        c.tag_lower(bg)
        c.tag_lower(bd)
        bar = c.create_line(p(16), H - p(2), W - p(16), H - p(2), fill=TXT, width=max(1, p(2)), capstyle="round")
        c.bind("<ButtonRelease-1>", lambda e: (not any(t2.startswith("a") for i in c.find_overlapping(e.x, e.y, e.x, e.y)
                                                        for t2 in c.gettags(i))) and (self.b["open_panel"](), self._toast_close()))
        c.bind("<Button-3>", lambda e: self._toast_close())
        c.bind("<Enter>", lambda e: self._toast_hover(True))
        c.bind("<Leave>", lambda e: self._toast_hover(False))
        # konum: mini göstergenin üstü, yoksa sağ alt köşe
        l, top, r, b = _work_area()
        if self.visible and not self.small:
            x = self.root.winfo_x() + self.W - W
            y0 = self.root.winfo_y() - H - p(10)
            if y0 < top:
                y0 = self.root.winfo_y() + self.H + p(10)
        else:
            x, y0 = r - W - p(16), b - H - p(16)
            if self.visible:  # küçük hâldeyken onun üstüne
                y0 = min(y0, self.root.winfo_y() - H - p(10))
        x, y0 = max(l, min(x, r - W)), max(top, min(y0, b - H))
        tw.geometry(f"{W}x{H}+{x}+{y0 + p(14)}")
        tw.deiconify()
        try:
            h = u32.GetParent(tw.winfo_id()) or tw.winfo_id()
            u32.SetWindowLongW(h, -20, u32.GetWindowLongW(h, -20) | 0x80 | 0x08000000)
        except Exception:
            pass
        self.tst = {"left": 7.0 if not acts else 10.0, "total": 7.0 if not acts else 10.0, "hover": False, "bar": bar,
                    "c": c, "W": W, "H": H}

        def slide(i: int = 0) -> None:
            if self.tw is not tw:
                return
            k = 1 - (1 - i / 10) ** 3
            tw.attributes("-alpha", 0.97 * k)
            tw.geometry(f"+{x}+{int(y0 + p(14) * (1 - k))}")
            if i < 10:
                tw.after(16, slide, i + 1)
        slide()
        tw.after(100, self._toast_tick)

    def _glow_text_on(self, c, x, y, text, font):
        ids = [c.create_text(x + dx, y + dy, text=text, font=font, fill=HALO, anchor="w") for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1))]
        ids.append(c.create_text(x, y, text=text, font=font, fill=TXT, anchor="w"))
        return ids

    def _rrect_on(self, c, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
               x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return c.create_polygon(pts, smooth=True, **kw)

    def _toast_hover(self, on: bool) -> None:
        if self.tw is not None:
            self.tst["hover"] = on

    def _toast_tick(self) -> None:
        if self.tw is None:
            return
        s = self.tst
        if not s["hover"]:
            s["left"] -= 0.1
        frac = max(0.0, s["left"] / s["total"])
        x0 = self.p(16)
        s["c"].coords(s["bar"], x0, s["H"] - self.p(2), x0 + (s["W"] - 2 * x0) * frac, s["H"] - self.p(2))
        if s["left"] <= 0:
            self._toast_close()
            return
        self.tw.after(100, self._toast_tick)

    def _toast_close(self) -> None:
        tw, self.tw = self.tw, None
        if tw is None:
            return

        def fade(i: int = 0) -> None:
            try:
                tw.attributes("-alpha", 0.97 * (1 - i / 8))
                if i < 8:
                    tw.after(16, fade, i + 1)
                else:
                    tw.destroy()
                    self.root.after(250, self._next_toast)
            except Exception:
                pass
        fade()

    # ---------------------------------------------------------------- veriler
    def _paint(self) -> None:
        try:
            d = self.b["data"]()
        except Exception:
            return
        c, p = self.cv, self.p
        good = d.get("ok") is not False
        col = OK if good else BAD
        c.itemconfig("dot", fill=col)
        last = lambda xs: next((v for v in reversed(xs) if v), None)
        dc, rb = last(d["dc"]), last(d["rb"])
        if self.small:
            c.itemconfig("pdc", text=f"DC {dc if dc else '—'}")
            c.itemconfig("prb", text=f"RB {rb if rb else '—'}")
            return
        c.itemconfig("state", text="AKTİF" if good else "ENGEL", fill=col)
        busy = time.time() < self.flash_until
        c.itemconfig("b1tx", text="YENİLENİYOR…" if busy else "DISCORD'U YENİLE")
        for key, run, xs, v in (("dc", d["discord"], d["dc"], dc), ("rb", d["roblox"], d["rb"], rb)):
            y = p(68 + (0 if key == "dc" else 32))
            c.itemconfig(key + "nm", fill=TXT if run else FAINT)
            c.itemconfig(key + "ms", text=str(v) if v else "—", fill=TXT if run else FAINT)
            vals = [x for x in xs if x][-12:]
            if len(vals) >= 2:
                lo, hi = min(vals), max(vals)
                span = max(hi - lo, 8)
                x0, x1 = p(146), p(204)
                pts = []
                for i, val in enumerate(vals):
                    pts += [x0 + (x1 - x0) * i / (len(vals) - 1), y + p(7) - p(14) * (val - lo) / span]
            else:
                pts = [p(146), y, p(204), y]
            c.coords(key + "sp", *pts)
            c.coords(key + "sh", *pts)
            c.itemconfig(key + "sp", fill=TXT if run else FAINT)
            c.itemconfig(key + "sh", fill=HALO if run else BG)
