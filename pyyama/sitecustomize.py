# RaiEdition Köprü · Python kancası (kullanıcı PYTHONPATH'ine eklenir, köprü her açılışta yeniler).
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
