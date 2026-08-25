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

    def portconf(self):
        """Port profiles (All / Disabled / per-VLAN...)."""
        return self._net("GET", "/rest/portconf").get("data", [])

    def wlans(self):
        return self._net("GET", "/rest/wlanconf").get("data", [])

    def firewall_rules(self):
        return self._net("GET", "/rest/firewallrule").get("data", [])

    def firewall_groups(self):
        return self._net("GET", "/rest/firewallgroup").get("data", [])

    def port_forwards(self):
        return self._net("GET", "/rest/portforward").get("data", [])

    def _v2(self, path):
        """The undocumented v2 surface (UniFi OS 3.x+) — read-only here;
        Ubiquiti reshuffles it between releases, so callers must tolerate
        failures."""
        site = urllib.parse.quote(self.site, safe="")
        data = self._req("GET", f"{self._prefix()}/v2/api/site/{site}/{path}")
        return data if isinstance(data, list) else data.get("data", [])

    def traffic_rules(self):
        return self._v2("trafficrules")

    def firewall_policies(self):
        """Zone-based firewall policies (replaces classic rules on new
        UniFi OS)."""
        return self._v2("firewall-policies")

    def firewall_zones(self):
        return self._v2("firewall/zone")

    # ---- safe writes: nothing here can take a network down ----

    def block_client(self, mac, block=True):
        return self._net("POST", "/cmd/stamgr",
                         {"cmd": "block-sta" if block else "unblock-sta",
                          "mac": (mac or "").lower()})

    def locate(self, mac, on=True):
        """Blink the device's LED — the which-AP-is-which button."""
        return self._net("POST", "/cmd/devmgr",
                         {"cmd": "set-locate" if on else "unset-locate",
                          "mac": (mac or "").lower()})

    def restart_device(self, mac):
        return self._net("POST", "/cmd/devmgr",
                         {"cmd": "restart", "mac": (mac or "").lower(),
                          "reboot_type": "soft"})

    def update_device(self, device_id, body):
        return self._net("PUT", f"/rest/device/{device_id}", body)

    def set_port(self, mac, port_idx, name=None, poe_mode=None,
                 forward=None, native_id=None, autoneg=None, speed=None,
                 full_duplex=None, isolation=None, mirror_from=None):
        """Apply a port override (merged with existing overrides). Modern
        UniFi does per-port config through override fields, not the old
        All/Disabled profiles:
          forward   all (trunk every network) | native (access: native
                    network only) | disabled (port off)
          native_id networkconf _id for the untagged/native network
          autoneg   True = auto (clears any fixed speed); False needs speed
        """
        port_idx = int(port_idx)
        dev = next((d for d in self.devices()
                    if d.get("mac") == mac), None)
        if dev is None:
            raise UnifiError(f"no UniFi device with mac {mac}")
        overrides = dev.get("port_overrides") or []
        ov = next((o for o in overrides
                   if o.get("port_idx") == port_idx), None)
        if ov is None:
            ov = {"port_idx": port_idx}
            overrides.append(ov)
        if name is not None:
            ov["name"] = name
        if mirror_from is not None:
            # this port becomes a SPAN destination echoing mirror_from.
            # mirror_from=0/"" turns it back into a normal switch port.
            if mirror_from:
                ov["op_mode"] = "mirror"
                ov["mirror_port_idx"] = int(mirror_from)
            else:
                ov["op_mode"] = "switch"
                ov.pop("mirror_port_idx", None)
        if poe_mode is not None:
            if poe_mode not in ("auto", "off", "pasv24", "passthrough"):
                raise UnifiError("poe_mode must be auto/off/pasv24/passthrough")
            ov["poe_mode"] = poe_mode
        if forward is not None:
            if forward not in ("all", "native", "customize", "disabled"):
                raise UnifiError("forward must be all/native/customize/disabled")
            ov["forward"] = forward
        if native_id:
            ov["native_networkconf_id"] = native_id
        if isolation is not None:
            ov["isolation"] = bool(isolation)
        if autoneg is True:
            ov["autoneg"] = True
            ov.pop("speed", None)
            ov.pop("full_duplex", None)
        elif autoneg is False:
            if int(speed or 0) not in (10, 100, 1000, 2500, 10000):
                raise UnifiError("fixed speed must be 10/100/1000/2500/10000")
            ov["autoneg"] = False
            ov["speed"] = int(speed)
            ov["full_duplex"] = full_duplex is not False
        return self.update_device(dev["_id"],
                                  {"port_overrides": overrides})


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def summarize_devices(devices):
    """Trim stat/device to what the UI and map need."""
    out = []
    for d in devices:
        ovmap = {o.get("port_idx"): o
                 for o in d.get("port_overrides") or []}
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
                "enable": p.get("enable", True),
                "speed": p.get("speed"),
                "poe": p.get("poe_enable"),
                "poe_mode": p.get("poe_mode"),
                "poe_power": _f(p.get("poe_power")),
                "poe_capable": bool(p.get("port_poe")),
                "media": p.get("media"),
                "autoneg": p.get("autoneg", True),
                "full_duplex": p.get("full_duplex", True),
                "isolation": bool(p.get("isolation")),
                "forward": (ovmap.get(p.get("port_idx")) or {}).get(
                    "forward", p.get("forward") or "all"),
                "native_id": (ovmap.get(p.get("port_idx")) or {}).get(
                    "native_networkconf_id",
                    p.get("native_networkconf_id") or ""),
                "op_mode": (ovmap.get(p.get("port_idx")) or {}).get(
                    "op_mode", p.get("op_mode") or "switch"),
                "mirror_from": (ovmap.get(p.get("port_idx")) or {}).get(
                    "mirror_port_idx"),
            } for p in d.get("port_table") or []],
        })
    # hierarchical order: gateway, then switches by hops from it
    # (aggregation before edge), then APs — not the API's arbitrary order
    by_mac = {d["mac"]: d for d in out}

    def depth(d, seen=frozenset()):
        if d.get("type") in ("udm", "ugw", "uxg"):
            return 0
        up = d.get("uplink_mac")
        if not up or up not in by_mac or d["mac"] in seen:
            return 98          # unknown/offline uplink sinks to the bottom
        return min(98, depth(by_mac[up], seen | {d["mac"]}) + 1)

    rank = {"udm": 0, "ugw": 0, "uxg": 0, "usw": 1, "uap": 2}
    out.sort(key=lambda d: (rank.get(d.get("type"), 3), depth(d),
                            (d.get("name") or "").lower()))
    return out
