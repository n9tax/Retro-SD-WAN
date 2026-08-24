"""Minimal UniFi controller client (UDM / UniFi OS and classic
controllers), stdlib only. Read access to devices/clients/networks and
enough write access for port power-cycles later.

The UDM's TLS cert is self-signed — verification is deliberately off;
these boxes live on the management LAN.
"""
import http.cookiejar
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request


class UnifiError(Exception):
    pass


class UnifiClient:
    def __init__(self, url, username, password, site="default"):
        self.base = (url or "").rstrip("/")
        if not self.base.startswith("http"):
            self.base = "https://" + self.base
        self.username, self.password = username, password
        self.site = site or "default"
        self.is_udm = None
        self.csrf = None
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.HTTPSHandler(context=ctx))

    def _req(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method)
        req.add_header("Content-Type", "application/json")
        if self.csrf:
            req.add_header("X-CSRF-Token", self.csrf)
        try:
            resp = self.op.open(req, timeout=15)
        except urllib.error.HTTPError as e:
            raise UnifiError(f"HTTP {e.code} on {path}: "
                             f"{e.read()[:200].decode(errors='replace')}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise UnifiError(f"can't reach controller at {self.base}: {e}")
        self.csrf = resp.headers.get("X-CSRF-Token") or self.csrf
        raw = resp.read()
        return json.loads(raw) if raw.strip() else {}

    def login(self):
        creds = {"username": self.username, "password": self.password}
        try:                          # UniFi OS (UDM, UDM-Pro, UDR...)
            self._req("POST", "/api/auth/login", creds)
            self.is_udm = True
        except UnifiError:
            self._req("POST", "/api/login", creds)   # classic controller
            self.is_udm = False
        self._resolve_site()

    def _prefix(self):
        return "/proxy/network" if self.is_udm else ""

    def _resolve_site(self):
        """The API path wants the site's internal short name; humans type
        the display name ('N9TAX Labs'). Map one to the other."""
        try:
            sites = self._req(
                "GET", self._prefix() + "/api/self/sites").get("data", [])
        except UnifiError:
            return
        want = (self.site or "default").strip().lower()
        for s in sites:
            if want in ((s.get("name") or "").lower(),
                        (s.get("desc") or "").lower()):
                self.site = s["name"]
                return
        if sites:
            self.site = sites[0]["name"]   # single-site box: just use it

    def _net(self, method, path, body=None):
        site = urllib.parse.quote(self.site, safe="")
        return self._req(method, f"{self._prefix()}/api/s/{site}{path}",
                         body)

    def devices(self):
        return self._net("GET", "/stat/device").get("data", [])

    def clients(self):
        return self._net("GET", "/stat/sta").get("data", [])

    def networks(self):
        return self._net("GET", "/rest/networkconf").get("data", [])

    def power_cycle(self, device_mac, port_idx):
        return self._net("POST", "/cmd/devmgr",
                         {"cmd": "power-cycle", "mac": device_mac,
                          "port_idx": int(port_idx)})


def summarize_devices(devices):
    """Trim stat/device to what the UI and map need."""
    out = []
    for d in devices:
        out.append({
            "name": d.get("name") or d.get("model") or d.get("mac"),
            "model": d.get("model"),
            "type": d.get("type"),          # ugw/usw/uap/udm
            "mac": d.get("mac"),
            "ip": d.get("ip"),
            "state": d.get("state"),        # 1 = connected
            "version": d.get("version"),
            "uplink_mac": (d.get("uplink") or {}).get("uplink_mac"),
            "uplink_port": (d.get("uplink") or {}).get("uplink_remote_port"),
            "ports": [{
                "idx": p.get("port_idx"),
                "name": p.get("name"),
                "up": p.get("up"),
                "speed": p.get("speed"),
                "poe": p.get("poe_enable"),
                "poe_power": p.get("poe_power"),
            } for p in d.get("port_table") or []],
        })
    return out
