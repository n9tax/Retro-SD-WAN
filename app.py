#!/usr/bin/env python3
"""Retro SD-WAN — web GUI for retro-telephony network configuration.

Manages multiple Cisco IOS devices (voice routers, Catalyst switches) over
serial consoles or telnet vtys, and serves a single-page GUI for T1/PRI
provisioning, call routing, ethernet/VLAN management, switch port + PoE
control, and call-history collection for simulated billing.
"""
import atexit
import functools
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import quote

from flask import (Flask, g, jsonify, request, send_file, send_from_directory,
                   Response, redirect, session)

from router.session import RouterSession, RouterError
from router.parser import parse_running_config
from router.generate import (generate_t1_commands, generate_dial_peer_commands,
                             generate_ethernet_commands, generate_ospf_commands,
                             generate_plar_commands,
                             ValidationError,
                             DS0_SIGNALING_TYPES, PRI_SWITCH_TYPES)
from router import aaa as aaamod
from router import auth as authmod
from router import backup as backupmod
from router import cabling as cablingmod
from router import callaudit as auditmod
from router import cdr as cdrmod
from router import circuits as circuitsmod
from router import hide as hidemod
from router import history as historymod
from router import linetest as linemod
from router import logins as loginsmod
from router import netmap as netmapmod
from router import twin as twinmod
from router import pbx as pbxmod
from router import pbxaudio
from router import callflow
from router import timetemp
from router import ownvoice
from router import phonebook as phonebookmod
from router import radius as radiusmod
from router import showmap as showmapmod
from router import syslog as syslogmod
from router import snmp as snmpmod
from router import traffic as trafficmod
from router import unifi as unifimod
from router import switch as switchmod
from router import phones as phonesmod
from router import xmlapps as xmlmod
from router import security as secmod
from router import dialplan as dialplanmod
from router import ivr as ivrmod
from router import pathtrace as pathmod
from router import capture as capmod
from router import routing as routingmod
from router import dns as dnsmod
from router import monitor as monitormod
from router import trunkview as trunkmod
from router import totalcontrol as tcmod
from router import tcsettings
from router import users as usersmod
from router import confdiff as confdiffmod

BASE = os.path.dirname(os.path.abspath(__file__))
# config.json and data/ sit beside the program unless RETRO_SDWAN_HOME says
# otherwise; the tests use it to stay away from the real ones
HOME = os.environ.get("RETRO_SDWAN_HOME") or BASE
CONFIG_PATH = os.path.join(HOME, "config.json")
DATA_DIR = os.path.join(HOME, "data")
NETMAP_PATH = os.path.join(DATA_DIR, "netmap.json")

DEFAULT_DEVICES = [
    {
        "id": "n9taxbell", "name": "n9taxbell (2851)", "role": "router",
        "transport": "serial",
        "serial": {"port": "/dev/ttyS0", "baud": 9600},
        "telnet": {"host": "172.24.9.1", "port": 23},
        "enable_password": "cisco", "login_password": "cisco", "login_username": "",
    },
    {
        "id": "switch1", "name": "3850 48P", "role": "switch",
        "transport": "serial",
        "serial": {"port": "/dev/ttyUSB0", "baud": 9600},
        "telnet": {"host": "172.24.9.2", "port": 23},
        "enable_password": "cisco", "login_password": "cisco", "login_username": "",
    },
]

DEFAULT_SETTINGS = {
    "devices": DEFAULT_DEVICES,
    "billing": {"rate_per_minute": 0.10, "minimum_sec": 0},
    "cdr_autopoll": {"enabled": False, "interval_sec": 60},
    "listen": {"host": "0.0.0.0", "port": 8080},
    "https": {"enabled": False},
    # how long a sign-in lasts; the accounts are in data/users.json
    "auth": {"session_hours": 168},
    # The address phones and routers fetch files from. Empty = whatever
    # address the browser used, which is wrong when that's a name the
    # phones can't look up — set it on a server.
    "app_host": "",
    # how often an open dashboard re-reads the interfaces
    "traffic": {"interval_sec": 30},
    # Background collection: every device with an SNMP community is polled
    # every interval_sec whether or not anyone is watching, and the rates are
    # stored (history retention per tier). Devices without SNMP are read over
    # the CLI only while a dashboard is open.
    "monitoring": {"background": True, "interval_sec": 60,
                   "raw_hours": 48, "min5_days": 30, "hour_days": 365,
                   "snmp_timeout": 2, "snmp_retries": 1,
                   # how often every router is asked which phone lines are in use
                   "lines_sec": 20},
    # every device's running-config, automatically every interval_hours (and
    # on demand), keeping the last `keep` versions
    "backups": {"enabled": True, "interval_hours": 24, "keep": 100},
    # the log server (router/syslog.py): how long messages are kept, and how
    # big their file may get before the oldest go sooner
    "syslog": {"enabled": True, "days": 30, "max_mb": 2000, "port": 514},
    # goes in front of a port's description when it is shut here, and comes
    # off when it is enabled; earlier = messages used before, known ones too
    "port_shut": {"message": "UNUSED", "keep_old": True, "earlier": []},
    # what the call audit can't read from a config: the circuits between
    # places (router/circuits.py), a short code for each place, and the
    # numbers on phone systems the app doesn't manage. retired = circuit
    # numbers that were deleted and aren't given out again.
    "call_audit": {"circuits": [], "codes": {}, "systems": [], "retired": []},
    "phones": {
        "gmt_offset_sec": -18000,   # phone display timezone (UTC-5)
        "models": {},               # flat MAC -> phones.PHONE_MODELS key
        "sip_transport": "udp",     # 88xx cnf.xml transport (CME is UDP)
        "firmware_load": "",        # 88xx load name; empty = leave alone
        "option_150": False,        # see phones.generate_cme_setup
        # XML phone services (router/xmlapps.py). idle_seconds 0 = don't
        # take over the phone's idle screen at all.
        "idle_seconds": 0,
        "idle_text": "",
        "top_text": "",      # SPA top status bar (Station_Display_Name)
        "vvx_background": "",  # media/<file> served to VVX as wallpaper
        # VVX idle-browser screensaver: minutes until it kicks in, 0 = off.
        # Renders /api/prov/ssaver.xhtml full-screen — the ONE surface on a
        # VVX with no chrome and no dimming gradient over it.
        "vvx_screensaver_min": 0,
    },
}

_settings_lock = threading.Lock()


def load_settings():
    with _settings_lock:
        stored = {}
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH) as f:
                stored = json.load(f)
        merged = json.loads(json.dumps(DEFAULT_SETTINGS))
        for k, v in stored.items():
            if k == "devices":
                merged["devices"] = v
            elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = v
        # the trunk's settings (and its password) live in sip_trunk only; an
        # older version kept a second copy inside the dial plan
        if isinstance(merged.get("dial_plan"), dict):
            merged["dial_plan"].pop("sip_trunk", None)
        # migrate a legacy single-device config
        if "devices" not in stored and any(
                k in stored for k in ("transport", "serial", "telnet")):
            d = dict(DEFAULT_DEVICES[0])
            for k in ("transport", "serial", "telnet", "enable_password",
                      "login_password", "login_username"):
                if k in stored:
                    d[k] = stored[k]
            merged["devices"][0] = d
        return merged


def save_settings(s):
    """Written to a new file and swapped in, so a crash or a full disk can't
    leave half a config behind. Only the owner may read it: it holds every
    device's passwords."""
    with _settings_lock:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            os.chmod(tmp, 0o600)
            json.dump(s, f, indent=2)
        os.replace(tmp, CONFIG_PATH)


def ios_devices(s=None, off=False):
    """The configured devices that speak IOS (a Total Control doesn't, so
    traffic, backups and the like skip it). off: also the deactivated ones."""
    return [d for d in (s or load_settings())["devices"] if d.get("role") != "tc" and (off or not d.get("off"))]


def _in_use(conf):
    """conf again, unless the device is deactivated on the Devices tab. Everything
    that contacts one passes here: hub.session(), each new login of a session
    somebody still holds, and whatever goes by SNMP."""
    if conf.get("off"):
        raise RouterError(f"{conf.get('name') or conf['id']} is deactivated (Devices tab)")
    return conf


app = Flask(__name__, static_folder=os.path.join(BASE, "static"), static_url_path="")
store = cdrmod.CdrStore(os.path.join(DATA_DIR, "cdr.sqlite"))
_capture = capmod.Capture(DATA_DIR)
_links = monitormod.LinkWatcher()


class DeviceHub:
    """One RouterSession + cached parsed state per configured device."""

    def __init__(self):
        self.sessions = {}
        self.state = {}
        self.lock = threading.Lock()
        self.closing = False

    def device_conf(self, dev_id):
        for d in load_settings()["devices"]:
            if d["id"] == dev_id:
                return d
        raise ValidationError(f"unknown device {dev_id!r}")

    def ids(self):
        return [d["id"] for d in load_settings()["devices"]]

    def default_id(self, role=None):
        for d in load_settings()["devices"]:
            if role is None or d.get("role") == role:
                return d["id"]
        raise ValidationError(f"no configured device with role {role!r}")

    def session(self, dev_id) -> RouterSession:
        with self.lock:
            if self.closing:
                raise RouterError("the app is shutting down")
            conf = _in_use(self.device_conf(dev_id))
            if dev_id not in self.sessions:
                cls = (tcmod.ArcSession if conf.get("role") == "tc"
                       else RouterSession)
                self.sessions[dev_id] = cls(
                    lambda d=dev_id: _in_use(self.device_conf(d)))
            return self.sessions[dev_id]

    def dev_state(self, dev_id):
        with self.lock:
            return self.state.setdefault(dev_id, {
                "raw_config": "", "parsed": None,
                "version": "", "last_refresh": None})

    def drop_session(self, dev_id):
        with self.lock:
            s = self.sessions.pop(dev_id, None)
        if s:
            s.disconnect()

    def forget_device(self, dev_id):
        """Its settings changed: hang up and drop what was read from it (the
        same entry may now point at a different box)."""
        self.drop_session(dev_id)
        with self.lock:
            self.state.pop(dev_id, None)

    def let_go(self):
        """Log out of everything, for now: a router has only a few lines, and the
        other server needs them."""
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for s in sessions:
            s.closed = True
            threading.Thread(target=getattr(s, "hang_up", s.disconnect), daemon=True).start()

    def close_all(self):
        """The app is stopping: log out of every device, all at once.

        This matters more than it looks: the ssh client runs in its own
        session (start_new_session), so killing the app does NOT kill it —
        the child lives on holding a vty line. Five restarts and the
        router stops accepting SSH entirely, which is exactly how the
        road case became unmanageable (vtys idle for five days).
        """
        with self.lock:
            self.closing = True
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for s in sessions:               # a request still holding one must not log in again
            s.closed = True

        def bye(s):
            try:
                getattr(s, "hang_up", s.disconnect)()
            except Exception:
                pass
        threads = [threading.Thread(target=bye, args=(s,), daemon=True) for s in sessions]
        try:
            for t in threads:
                t.start()
        except RuntimeError:             # too late for threads (interpreter exit)
            for s in sessions:
                bye(s)
            return
        for t in threads:
            t.join(15)


hub = DeviceHub()


@atexit.register
def _hangup_sessions():
    hub.close_all()


def _sig_hangup(signum, _frame):
    hub.close_all()
    raise SystemExit(0)


for _s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    try:
        # never override an inherited "ignore" — nohup sets SIGHUP to
        # SIG_IGN on purpose, and replacing it would make the app exit
        # the moment its launching shell goes away
        if signal.getsignal(_s) is signal.SIG_IGN:
            continue
        signal.signal(_s, _sig_hangup)
    except (ValueError, OSError):
        pass          # not the main thread / not supported here


def req_device(role=None):
    """Resolve the device id for this request (query param or JSON body)."""
    dev = request.values.get("device")
    if not dev and request.is_json:
        dev = (request.json or {}).get("device")
    return dev or hub.default_id(role)


_LOGLINE_RE = re.compile(r"^\*\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2}")


def refresh_state(dev_id):
    if hub.device_conf(dev_id).get("role") == "tc":
        raise ValidationError("the Total Control has no running-config to "
                              "refresh — its tabs read the chassis live")
    sess = hub.session(dev_id)
    raw = sess.run("show running-config", timeout=240)
    # async console log lines can interleave with the transfer; drop them
    raw = "\n".join(l for l in raw.splitlines() if not _LOGLINE_RE.match(l))
    version = sess.run("show version", timeout=60)
    st = hub.dev_state(dev_id)
    st["raw_config"] = raw
    st["parsed"] = parse_running_config(raw)
    st["version"] = version
    st["last_refresh"] = time.time()
    return st


def parsed_or_refresh(dev_id):
    st = hub.dev_state(dev_id)
    if st["parsed"] is None:
        refresh_state(dev_id)
    return hub.dev_state(dev_id)["parsed"]


def api_error(e, code=500):
    return jsonify({"error": str(e)}), code


@app.errorhandler(RouterError)
def _router_err(e):
    return api_error(e, 502)


@app.errorhandler(tcmod.TcError)
def _tc_err(e):
    return api_error(e, 502)


@app.errorhandler(ValidationError)
def _val_err(e):
    return api_error(e, 400)


# ---------------- sign-in to this app ----------------
# Accounts live in data/users.json (router/users.py); no accounts = no
# sign-in. After /login.html the browser holds a signed cookie with the user
# name and a fingerprint of the stored hash, so changing a password signs
# that user's other browsers out, and removing a user signs them out.
# Everyone signed in can use every tab; "admin" only means managing users.

_users = usersmod.Users(os.path.join(DATA_DIR, "users.json"))


def _adopt_shared_password():
    """Older versions kept one password for everybody in config.json."""
    s = load_settings()
    if "ui_password" not in s:
        return
    old = s.pop("ui_password")
    if old:
        _users.adopt(old)
    save_settings(s)


_adopt_shared_password()


def _secret_key():
    path = os.path.join(DATA_DIR, "secret_key")
    try:
        with open(path, "rb") as f:
            key = f.read()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    os.makedirs(DATA_DIR, exist_ok=True)
    key = secrets.token_bytes(32)
    with open(path, "wb") as f:
        f.write(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


app.secret_key = _secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_NAME="retro_sdwan",
                  SESSION_COOKIE_SECURE=bool(
                      load_settings().get("https", {}).get("enabled")))
_login_limiter = authmod.LoginLimiter(max_failures=5, window_sec=300)
_PUBLIC_PATHS = {twinmod.PATH, "/login.html", "/api/login", "/style.css", "/theme.js",
                 "/fonts/WebPlus_IBM_VGA_8x16.woff"}
# Phones and the router fetch provisioning/media files unauthenticated, and
# so do the phones' XML service screens — a phone has nowhere to type a
# password.
_PHONE_PATHS = ("/api/prov/", "/api/media/", "/api/xml/")


# all a user with a temporary password may do
_CHANGE_PATHS = {"/api/account/password", "/api/logout"}


def _mark(user):
    return hmac.new(app.secret_key, f"{user['name']}\n{user['hash']}".encode(),
                    hashlib.sha256).hexdigest()


def _current_user():
    if session.get("exp", 0) <= time.time():
        return None
    user = _users.get(session.get("user"))
    if user and hmac.compare_digest(str(session.get("mark", "")), _mark(user)):
        return user
    return None


def _start_session(name):
    secs = max(1, float(load_settings()["auth"].get("session_hours", 168))) * 3600
    app.permanent_session_lifetime = secs
    user = _users.get(name)
    session.clear()
    session.permanent = True
    session["user"] = user["name"]
    session["mark"] = _mark(user)
    session["exp"] = time.time() + secs


@app.before_request
def _ui_auth():
    g.user = None
    if request.path in _PUBLIC_PATHS or request.path.startswith(_PHONE_PATHS):
        return None
    if not _users.any():
        return None
    g.user = _current_user()
    if g.user and (not g.user.get("must_change") or request.path in _CHANGE_PATHS):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "choose a new password first" if g.user else "sign in first",
                        "login": True}), 401
    return redirect("/login.html?next=" + quote(request.full_path.rstrip("?")))


@app.after_request
def _no_secrets(r):
    """Pages show the commands that were sent and what the router said. Not the
    passwords in them, whichever page it is."""
    if r.is_json and not r.direct_passthrough and re.search(rb'"(\w*commands|command)"', r.get_data()):
        data = r.get_json(silent=True)
        clean = hidemod.response(data)
        if clean != data:
            r.set_data(json.dumps(clean))
    return r


def _limited(key):
    wait = _login_limiter.blocked(key)
    return wait and api_error(f"too many wrong passwords — try again in {wait} s", 429)


@app.route("/api/login", methods=["POST"])
def api_login():
    if not _users.any():
        return jsonify({"ok": True})
    key = "ip:" + (request.remote_addr or "?")
    if stop := _limited(key):
        return stop
    body = request.get_json(silent=True) or {}
    user = _users.check(body.get("user"), body.get("password"))
    # the name only when it's a real one: people type passwords into that box
    known = _users.get(body.get("user"))
    print(f"[login] {known['name'] if known else 'unknown user'} from {request.remote_addr}: "
          f"{'OK' if user else 'DENIED'}", flush=True)
    if not user:
        _login_limiter.fail(key)
        return api_error("wrong user name or password", 401)
    _login_limiter.clear(key)
    _users.signed_in(user["name"])
    _start_session(user["name"])
    return jsonify({"ok": True, "must_change": bool(user.get("must_change"))})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


# ---------------- accounts (the page behind the initials, top right) ----------------

def _public_user(u):
    return u and {"name": u["name"], "admin": bool(u.get("admin"))}


def _need_admin():
    if not (g.user and g.user.get("admin")):
        return api_error("only an admin can do this", 403)


@app.route("/api/account")
def api_account():
    s = load_settings()
    return jsonify({"user": _public_user(g.user),
                    "users": _users.list() if g.user and g.user.get("admin") else None,
                    "https": bool(s.get("https", {}).get("enabled")),
                    "app_host": s.get("app_host", "")})


@app.route("/api/account/password", methods=["POST"])
def api_account_password():
    """Your own password; the current one has to be typed as well."""
    if not g.user:
        return api_error("sign-in is off: add a user first", 400)
    key = "ip:" + (request.remote_addr or "?")
    if stop := _limited(key):
        return stop
    body = request.json or {}
    if not _users.check(g.user["name"], body.get("current")):
        _login_limiter.fail(key)
        return api_error("the current password is wrong", 400)
    if not body.get("new"):
        return api_error("type a new password", 400)
    if body["new"] == body.get("current"):
        return api_error("that's the password you have now", 400)
    _users.set_password(g.user["name"], body["new"])
    print(f"[users] {g.user['name']} changed their password", flush=True)
    _start_session(g.user["name"])          # this browser stays in, the others don't
    return jsonify({"ok": True})


@app.route("/api/users", methods=["POST"])
def api_users_add():
    """Add a user. The first one switches the sign-in on: an admin, with the
    password they typed. Later ones pick their own at the first sign-in."""
    body = request.json or {}
    if not _users.any():
        if not body.get("password"):
            return api_error("type a password", 400)
        _users.add(body.get("name"), body["password"], admin=True, must_change=False)
        _start_session(body["name"])
        print(f"[users] sign-in switched on by {session['user']}", flush=True)
        return jsonify({"ok": True})
    if no := _need_admin():
        return no
    temp = _users.add(body.get("name"), body.get("password"), admin=body.get("admin"))
    print(f"[users] {g.user['name']} added {_users.get(body['name'])['name']}", flush=True)
    return jsonify({"ok": True, "password": temp})


@app.route("/api/users/<name>", methods=["POST", "DELETE"])
def api_users_change(name):
    """reset: a temporary password; admin: true/false; DELETE: remove."""
    if no := _need_admin():
        return no
    body = request.get_json(silent=True) or {}
    out = {"ok": True}
    if request.method == "DELETE":
        _users.remove(name)
        what = "removed"
    elif body.get("reset"):
        out["password"] = _users.set_password(name, body.get("password"), must_change=True)
        what = "reset the password of"
    elif "admin" in body:
        _users.set_admin(name, body["admin"])
        what = "made an admin:" if body["admin"] else "took admin from"
    else:
        return api_error("nothing to change", 400)
    print(f"[users] {g.user['name']} {what} {name}", flush=True)
    return jsonify(out)


# ---------------- RADIUS: who may dial in and who may into the gear ----------------

_radius_store = radiusmod.Store(os.path.join(DATA_DIR, "radius.json"))
_radius_log = radiusmod.Log(os.path.join(DATA_DIR, "radius.sqlite"))


def _dev_host(d):
    """The address a device is reached at, or None (serial cable only)."""
    return next((h for t in (d.get("transport"), "ssh", "telnet") if (h := (d.get(t) or {}).get("host"))), None)


_new_logins = {}         # address -> (user, password) while /api/security/login tries it
_new_login_lock = threading.Lock()


def _own_logins(ip, devices=None):
    """What this app itself signs in to the router at that address with."""
    new = _new_logins.get(ip)
    return ([new] if new else []) + [(d["login_username"], d["login_password"]) for d in devices or load_settings()["devices"]
            if _dev_host(d) == ip and d.get("login_username") and d.get("login_password")]


_radius = radiusmod.Server(_radius_store, _radius_log, own_logins=_own_logins)


def _our_address(host):
    """This machine's address as that device sees it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 9))
        return s.getsockname()[0]


@app.route("/api/radius")
def api_radius():
    last = _radius_log.last_login()
    have = {c["address"] for c in _radius_store.clients()}
    return jsonify({
        "enabled": _radius_store.read()["enabled"], "running": _radius.running, "error": _radius.error,
        "admin": bool(g.user and g.user.get("admin")),
        "users": [{**u, "last_login": last.get(u["name"])} for u in _radius_store.users()],
        "clients": _radius_store.clients(), "ignored": _radius.ignored, **_radius_log.recent(),
        "chassis": [{"id": d["id"], "name": d["name"], "done": _dev_host(d) in have}
                    for d in load_settings()["devices"] if d.get("role") == "tc" and not d.get("off")],
        "gear": [{"id": d["id"], "name": d["name"], "done": _dev_host(d) in have}
                 for d in ios_devices() if d.get("role") in ("router", "switch") and _dev_host(d)]})


@app.route("/api/radius/server", methods=["POST"])
def api_radius_server():
    if no := _need_admin():
        return no
    on = bool((request.json or {}).get("on"))
    if on:
        _radius.start()
        if _radius.error:
            return api_error(_radius.error, 409)
    else:
        _radius.stop()
    _radius_store.enable(on)
    print(f"[radius] switched {'on' if on else 'off'} by {g.user['name']}", flush=True)
    return jsonify({"ok": True})


_RADIUS_FIELDS = {"kind", "password", "level", "ip", "idle", "session", "expires", "disabled", "note"}


@app.route("/api/radius/users", methods=["POST"])
def api_radius_users():
    """{name, new, ..fields}. An empty password is made up and comes back once; a typed one doesn't."""
    if no := _need_admin():
        return no
    b = request.json or {}
    pw = _radius_store.set_user(b.get("name"), new=bool(b.get("new")), **{k: v for k, v in b.items() if k in _RADIUS_FIELDS})
    print(f"[radius] {g.user['name']} {'added' if b.get('new') else 'changed'} {b.get('name')}", flush=True)
    return jsonify({"ok": True, "password": None if b.get("password") else pw})


@app.route("/api/radius/users/<name>", methods=["GET", "DELETE"])
def api_radius_user(name):
    """GET: a dial-up user's password, to read out again."""
    if no := _need_admin():
        return no
    if request.method == "GET":
        return jsonify({"password": _radius_store.password(name)})
    _radius_store.remove_user(name)
    print(f"[radius] {g.user['name']} removed {name}", flush=True)
    return jsonify({"ok": True})


@app.route("/api/radius/clients", methods=["POST", "DELETE"])
def api_radius_clients():
    if no := _need_admin():
        return no
    b = request.json or {}
    if request.method == "DELETE":
        _radius_store.remove_client(b.get("address"))
        return jsonify({"ok": True})
    secret = _radius_store.set_client(b.get("address"), b.get("name"), b.get("kind"), b.get("secret"))
    return jsonify({"ok": True, "secret": None if b.get("secret") else secret})


@app.route("/api/radius/chassis", methods=["POST"])
def api_radius_chassis():
    """Point a Total Control's HiPer ARC at this server. Its own user list stays
    in use, so whoever could dial in still can."""
    if no := _need_admin():
        return no
    if not _radius.running:
        return api_error("switch the RADIUS server on first", 409)
    dev = req_device("tc")
    conf = hub.device_conf(dev)
    host = _dev_host(conf)
    if not host:
        return api_error("this chassis has no address (Devices tab)", 400)
    secret = _radius_store.set_client(host, conf["name"], "dialin")
    me = _our_address(host)
    cmds = tcsettings.arc_commands("radius", "", {
        "set authentication primary_server": me, "set authentication primary_secret": secret, "authentication remote": "ENABLED"})
    cmds += tcsettings.arc_commands("accounting", "", {
        "set accounting primary_server": me, "set accounting primary_secret": secret, "primary_accounting_server": "ENABLED"})
    sess = hub.session(dev)
    _, errors = sess.apply_config(cmds)
    saved = not errors and sess.save_config()
    hide = lambda t: t.replace(secret, "***")           # noqa: E731
    return jsonify({"ok": bool(saved), "commands": [hide(c) for c in cmds],
                    "errors": [{"command": hide(e["command"]), "output": hide(e["output"])} for e in errors]})


@app.route("/api/radius/gear", methods=["POST"])
def api_radius_gear():
    """Move a router's or switch's sign-in here. preview: only show the commands.
    Nothing is saved on the device: a power cycle still undoes it until then."""
    if no := _need_admin():
        return no
    if not _radius.running:
        return api_error("switch the RADIUS server on first", 409)
    b, dev = request.json or {}, req_device("router")
    conf = hub.device_conf(dev)
    host, sess = _dev_host(conf), hub.session(dev)
    known = host in {c["address"] for c in _radius_store.clients()}
    secret = "SECRET" if b.get("preview") else _radius_store.set_client(host, conf["name"], "gear")
    p = aaamod.plan(sess.run("show version", timeout=60), sess.run("show running-config", timeout=90), host,
                    _our_address(host), secret, conf.get("login_username"), conf.get("login_password"))
    hide = lambda c: re.sub(r"( (?:key|secret)) .*", r"\1 ***", c)          # noqa: E731
    out = {"commands": [hide(c) for c in p["commands"]]}
    if b.get("preview"):
        return jsonify({"ok": True, **out})

    def sign_in():
        t = int(time.time())
        fresh = RouterSession(lambda: conf)
        try:
            fresh.connect()
        except RouterError as e:
            return f"a new sign-in failed: {e}"
        finally:
            fresh.disconnect()
        if any(l["ok"] and l["client"] == conf["name"] and l["t"] >= t for l in _radius_log.recent(20)["logins"]):
            return None
        why = _radius.ignored.get(host, {}).get("why")
        return "the device didn't ask the RADIUS server" + (f" properly: {why}" if why else "; can it reach this machine?")
    r = aaamod.apply(sess, p, sign_in)
    if not r["ok"] and not known:
        _radius_store.remove_client(host)
    print(f"[radius] {g.user['name']}: {conf['name']} {'now asks RADIUS' if r['ok'] else 'NOT moved: ' + r['error']}", flush=True)
    return jsonify({**out, **r})


# ---------------- log server ----------------

def _syslog_conf():
    return load_settings()["syslog"]


_syslog = syslogmod.Server(syslogmod.Log(os.path.join(DATA_DIR, "syslog.sqlite"),
                                         _syslog_conf()["days"], _syslog_conf()["max_mb"]), int(_syslog_conf()["port"]))
atexit.register(_syslog.stop)            # what came in last goes to disk


@app.route("/api/logs")
def api_logs():
    """?who=<device id or address>&level=0-7&q=words&hours=&before=<id>&after=<id>"""
    a = request.args
    num = lambda k, default, lo, hi: min(hi, max(lo, a.get(k, default, type=int)))         # noqa: E731
    names = {_dev_host(d): d["name"] for d in load_settings()["devices"] if _dev_host(d)}
    who = a.get("who") or None
    if who and who in hub.ids():
        who = _dev_host(hub.device_conf(who)) or "-"
    limit = num("limit", 200, 1, 1000)
    rows = _syslog.log.find([who] if who else None, num("level", 7, 0, 7), a.get("q", ""), num("hours", 0, 0, 87600),
                            num("before", 0, 0, 1 << 60), num("after", 0, 0, 1 << 60), limit)
    return jsonify({"rows": [{**r, "who": names.get(r["ip"]) or r["host"] or r["ip"]} for r in rows],
                    "more": len(rows) == limit})


@app.route("/api/logs/state")
def api_logs_state():
    heard, gear = _syslog.log.senders(), []
    for d in load_settings()["devices"]:
        if d.get("role") not in ("router", "switch", "tc", "unifi") or not _dev_host(d):
            continue
        raw = (hub.dev_state(d["id"]) or {}).get("raw_config")
        if not raw and (vers := _backups.versions(d["id"])):
            raw = _backups.read(d["id"], vers[-1]["id"])
        gear.append({"id": d["id"], "name": d["name"], "address": _dev_host(d), "role": d["role"], "off": bool(d.get("off")),
                     "to": syslogmod.sends_to(raw) if raw and d["role"] in ("router", "switch") else None,
                     **heard.pop(_dev_host(d), {})})
    c = _syslog_conf()
    return jsonify({"running": _syslog.running, "error": _syslog.error, "lost": _syslog.lost, "enabled": c["enabled"],
                    "days": c["days"], "max_mb": c["max_mb"], "size_mb": round(_syslog.log.size_mb(), 1), "port": _syslog.port,
                    "admin": bool(g.user and g.user.get("admin")), "gear": gear,
                    "others": [{"id": ip, "name": x["host"] or ip, "address": ip, **x} for ip, x in heard.items()]})


@app.route("/api/logs/settings", methods=["POST"])
def api_logs_settings():
    if no := _need_admin():
        return no
    b, s = request.json or {}, load_settings()
    c = s["syslog"]
    for k, lo, hi in (("days", 1, 3650), ("max_mb", 10, 100000)):
        if k in b:
            if not isinstance(b[k], int) or not lo <= b[k] <= hi:
                raise ValidationError(f"{'days' if k == 'days' else 'the size limit'}: a number from {lo} to {hi}")
            c[k] = b[k]
    if "enabled" in b:
        c["enabled"] = bool(b["enabled"])
        if c["enabled"]:
            _syslog.start()
            if not _syslog.running:
                return api_error(_syslog.error, 409)
        else:
            _syslog.stop()
    save_settings(s)
    _syslog.log.days, _syslog.log.max_mb = c["days"], c["max_mb"]
    _syslog.log.tidy(force=True)
    print(f"[logs] {g.user['name']} set {c}", flush=True)
    return jsonify({"ok": True})


@app.route("/api/logs/point", methods=["POST"])
def api_logs_point():
    """{device, preview}: let a device send its log here, and nowhere else but to the
    other server of a pair. Saved
    once one of its messages has come in, unless that would also save changes
    somebody made earlier and hasn't saved."""
    if no := _need_admin():
        return no
    if not _syslog.running:
        return api_error("switch the log server on first", 409)
    b, dev = request.json or {}, (request.json or {}).get("device")
    conf = hub.device_conf(dev)
    host = _dev_host(conf)
    if conf.get("role") not in ("router", "switch", "tc") or not host:
        return api_error("this one has to be set up on the device itself", 400)
    sess, me, waiting = hub.session(dev), _our_address(host), []
    if conf["role"] == "tc":
        old = [a for a in re.findall(r"(?m)^\s*(\d+\.\d+\.\d+\.\d+)\s", sess.run("list syslogs"))]
        cmds = [f"delete syslog {a}" for a in old if a != me] + ([] if me in old else [f"add syslog {me} loglevel common"])
        if b.get("preview") or not cmds:
            return jsonify({"ok": True, "commands": cmds, "gone": [a for a in old if a != me]})
        _, errors = sess.apply_config(cmds)
        r = {"ok": not errors, "undone": False, "error": "; ".join(f"{e['command']}: {e['output']}" for e in errors) or None}
    else:
        sess.retry_now()
        running = sess.run("show running-config", timeout=90)
        p = syslogmod.plan(running, host, me, _twin.partner())
        cmds = p["commands"]
        waiting = syslogmod.unsaved(running, sess.run("show startup-config", timeout=90))
        if b.get("preview"):
            return jsonify({"ok": True, "commands": cmds, "gone": p["gone"], "unsaved": len(waiting)})
        t = time.time()
        r = syslogmod.apply(sess, p, lambda: _syslog.wait_for(host, t, 20))
    r["unsaved"] = len(waiting)
    r["saved"] = bool(r["ok"] and not waiting and sess.save_config())
    if r["ok"] and conf["role"] != "tc":
        _backup_device(dev, int(load_settings()["backups"]["keep"]))    # "Sends to" reads it after a restart
    print(f"[logs] {g.user['name']}: {conf['name']} {'sends its log here' if r['ok'] else 'NOT pointed here: ' + r['error']}", flush=True)
    return jsonify({**r, "commands": cmds})


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ---------------- devices / status ----------------

@app.route("/api/devices")
def api_devices():
    out = []
    for d in load_settings()["devices"]:
        sess = hub.sessions.get(d["id"])
        st = hub.dev_state(d["id"])
        out.append({
            "id": d["id"], "name": d["name"], "role": d.get("role", "router"),
            "off": bool(d.get("off")), "transport": d.get("transport", "serial"),
            "connected": bool(sess and sess.connected),
            "hostname": sess.hostname if sess else None,
            "last_refresh": st["last_refresh"],
        })
    # the UniFi controller rides the same selector as a virtual device
    u = load_settings().get("unifi") or {}
    if u.get("url") and u.get("username"):
        host = re.sub(r"^https?://", "", u["url"]).split("/")[0]
        out.append({"id": "unifi", "name": f"UniFi ({host})",
                    "role": "unifi", "transport": "api",
                    "connected": True, "hostname": host,
                    "last_refresh": None})
    if _pbx.available():                     # so does Asterisk, when it's on this machine
        out.append({"id": "pbx", "name": "Phone System", "role": "pbx", "transport": "local",
                    "connected": True, "hostname": "Phone System", "last_refresh": None})
    return jsonify({"devices": out,
                    "user": _public_user(g.user)})


@app.route("/api/state")
def api_state():
    dev = req_device()
    if dev == "unifi":
        u = load_settings().get("unifi") or {}
        host = re.sub(r"^https?://", "", u.get("url", "")).split("/")[0]
        return jsonify({"connected": bool(u.get("url")), "role": "unifi",
                        "hostname": host or "UniFi",
                        "transport": "controller API", "summary": None,
                        "version": "", "uptime": "", "last_refresh": None,
                        "options": {}})
    if dev == "pbx":
        st = _pbx.status()
        return jsonify({"connected": st["running"], "role": "pbx", "hostname": "Phone System",
                        "transport": "Asterisk on this server", "last_error": st["error"],
                        "summary": None, "version": "", "uptime": "", "last_refresh": None, "options": {}})
    conf = hub.device_conf(dev)
    sess = hub.sessions.get(dev)
    if conf.get("role") == "tc":
        return jsonify({
            "device": dev, "role": "tc", "name": conf["name"],
            "connected": bool(sess and sess.connected),
            "transport": sess.describe() if sess else "disconnected",
            "last_error": sess.last_error if sess else None,
            "hostname": (sess.hostname if sess else None) or conf["name"],
            "version": "", "uptime": "", "last_refresh": None,
            "summary": None, "options": {}})
    st = hub.dev_state(dev)
    parsed = st["parsed"]
    summary = None
    if parsed:
        summary = {
            "hostname": parsed["hostname"],
            "isdn_switch_type": parsed["isdn_switch_type"],
            "controllers": len(parsed["controllers"]),
            "dial_peers": len(parsed["dial_peers"]),
            "voice_ports": len(parsed["voice_ports"]),
            "interfaces": len(parsed["interfaces"]),
        }
    ver_line, uptime = "", ""
    for line in st["version"].splitlines():
        if line.startswith("Cisco IOS"):
            ver_line = line
        if "uptime is" in line:
            uptime = line.strip()
    return jsonify({
        "device": dev, "role": conf.get("role", "router"), "name": conf["name"],
        "connected": bool(sess and sess.connected),
        "transport": sess.describe() if sess else "disconnected",
        "last_error": sess.last_error if sess else None,
        "hostname": sess.hostname if sess else None,
        "version": ver_line, "uptime": uptime,
        "last_refresh": st["last_refresh"],
        "summary": summary,
        "options": {"ds0_signaling": DS0_SIGNALING_TYPES,
                    "pri_switch_types": PRI_SWITCH_TYPES},
    })


@app.route("/api/connect", methods=["POST"])
def api_connect():
    dev = req_device()
    kind = (request.json or {}).get("transport")
    desc = hub.session(dev).connect(kind)
    return jsonify({"ok": True, "transport": desc})


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    dev = req_device()
    if hasattr(hub.session(dev), "retry_now"):
        hub.session(dev).retry_now()
    st = refresh_state(dev)
    return jsonify({"ok": True, "hostname": st["parsed"]["hostname"],
                    "last_refresh": st["last_refresh"]})


@app.route("/api/config/raw")
def api_raw_config():
    dev = req_device()
    parsed_or_refresh(dev)
    return Response(hub.dev_state(dev)["raw_config"], mimetype="text/plain")


def _address_of(dev):
    """The IP address we connect to, "" over a serial cable."""
    host = _dev_host(hub.device_conf(dev)) or ""
    try:
        return socket.gethostbyname(host) if host else ""
    except OSError:
        return host


@app.route("/api/config/edit", methods=["POST"])
def api_config_edit():
    """An edited running-config: preview or apply what was changed.
    base: the text the edit began with. Only the difference to that is sent, so whatever changed on the
    device in the meantime stays. Nothing is applied when it may cut us off, unless `force` says so."""
    dev = req_device()
    body = request.json or {}
    new_text = body.get("config", "")
    if not new_text.strip():
        return api_error("empty config", 400)
    refresh_state(dev)   # diff against what's on the box RIGHT NOW
    old_text = hub.dev_state(dev)["raw_config"]
    base = body.get("base") or old_text
    cmds, warnings = confdiffmod.diff_configs(base, new_text)
    if not cmds:
        return jsonify({"commands": [], "warnings": warnings,
                        "results": [], "errors": [], "ok": True})
    if not confdiffmod.same(base, old_text):
        warnings.insert(0, "the config changed on the device since you opened it; only your own edits are sent")
    ask = confdiffmod.cutoff(old_text, cmds, _address_of(dev))
    if body.get("preview") or (ask and not body.get("force")):
        return jsonify({"commands": cmds, "warnings": warnings, "ask": ask})
    results, errors = hub.session(dev).apply_config(cmds, timeout=60)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/save", methods=["POST"])
def api_save():
    dev = req_device()
    if hub.device_conf(dev).get("role") == "tc":
        return api_tc_save()
    ok = hub.session(dev).save_config()
    return jsonify({"ok": ok})


@app.route("/api/command", methods=["POST"])
def api_command():
    dev = req_device()
    cmd = (request.json or {}).get("command", "").strip()
    if not cmd:
        return api_error("empty command", 400)
    if hub.device_conf(dev).get("role") == "tc" and tcmod.arc_blocked(cmd):
        return api_error(f"blocked: '{tcmod.arc_blocked(cmd)}' wipes, reboots "
                         "or drops every call on the HiPer ARC — use its "
                         "console for that", 400)
    if cmd.lower().startswith(("reload", "erase", "format", "delete /force")):
        return api_error("blocked: use the console cable for destructive "
                         f"commands like {cmd.split()[0]!r}", 400)
    sess = hub.session(dev)
    if hub.device_conf(dev).get("role") == "tc":
        return jsonify({"output": sess.run(cmd, timeout=120)})
    # exactly what was typed — except that exec-only commands in config
    # mode get the "do" IOS wants there (show run from (config)# just works)
    exec_word = cmd.split()[0].lower() in _EXEC_ONLY
    out = sess.run(cmd, timeout=120, verbatim=not exec_word)
    return jsonify({"output": out,
                    "prompt": f"{sess.hostname or 'router'}{sess.mode}#"})


_EXEC_ONLY = {"sh", "sho", "show", "ping", "trace", "traceroute", "wr", "write",
              "copy", "clear", "debug", "undebug", "un", "dir", "more"}


# ---------------- T1 / PRI (router) ----------------

@app.route("/api/t1")
def api_t1():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    ctrls = []
    for c in parsed["controllers"]:
        c = dict(c)
        related = {}
        for i in parsed["interfaces"]:
            if i["name"].startswith(f"Serial{c['id']}:"):
                related[i["name"].rsplit(":", 1)[1]] = i
        c["serial_interfaces"] = related
        ctrls.append(c)
    return jsonify({"controllers": ctrls,
                    "isdn_switch_type": parsed["isdn_switch_type"]})


def _t1_commands(dev, desired):
    parsed = parsed_or_refresh(dev)
    current = next((c for c in parsed["controllers"]
                    if c["id"] == desired.get("controller")), None)
    if current is None:
        raise ValidationError(f"controller T1 {desired.get('controller')!r} "
                              "not present on this device")
    return generate_t1_commands(current, desired, parsed["isdn_switch_type"])


@app.route("/api/t1/preview", methods=["POST"])
def api_t1_preview():
    dev = req_device("router")
    cmds, warnings = _t1_commands(dev, request.json or {})
    return jsonify({"commands": cmds, "warnings": warnings})


@app.route("/api/t1/apply", methods=["POST"])
def api_t1_apply():
    dev = req_device("router")
    cmds, warnings = _t1_commands(dev, request.json or {})
    results, errors = hub.session(dev).apply_config(cmds, timeout=30)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


# ---------------- ethernet (router) ----------------

ETH_PREFIXES = ("GigabitEthernet", "FastEthernet", "Ethernet", "Loopback", "Vlan")


@app.route("/api/ethernet")
def api_ethernet():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    brief = hub.session(dev).run("show ip interface brief", timeout=60)
    status = {}
    for line in brief.splitlines():
        parts = line.split()
        if len(parts) >= 6 and parts[0][0].isalpha():
            status[parts[0]] = {"oper": parts[-1], "admin_line": parts[-2]}
    ifaces = []
    for i in parsed["interfaces"]:
        if not i["name"].startswith(ETH_PREFIXES):
            continue
        row = dict(i)
        row.pop("raw_lines", None)
        row["is_subif"] = "." in i["name"]
        row.update(status.get(i["name"], {}))
        ifaces.append(row)
    return jsonify({"interfaces": ifaces})


@app.route("/api/ethernet/preview", methods=["POST"])
def api_ethernet_preview():
    cmds = generate_ethernet_commands(request.json or {})
    return jsonify({"commands": cmds})


@app.route("/api/ethernet/apply", methods=["POST"])
def api_ethernet_apply():
    dev = req_device("router")
    op, note = dict(request.json or {}), None
    if op.get("action") == "iface_update" and "shutdown" in op:
        note = _shut_note(dev, op.get("name", ""), bool(op["shutdown"]), op.get("description"), op.get("keep_old"))
        if note is not None:
            op["description"] = note
    cmds = generate_ethernet_commands(op)
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "described": note,
                    "results": results, "errors": errors})


# ---------------- OSPF (router) ----------------

@app.route("/api/ospf")
def api_ospf():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    ifnames = [i["name"] for i in parsed["interfaces"]
               if not i["name"].startswith(("Async", "Group-Async"))]
    return jsonify({"processes": parsed["ospf"], "interfaces": ifnames})


def _ospf_commands(dev, desired):
    parsed = parsed_or_refresh(dev)
    current = next((p for p in parsed["ospf"]
                    if p["process_id"] == int(desired.get("process_id", -1))), None)
    return generate_ospf_commands(current, desired)


@app.route("/api/ospf/preview", methods=["POST"])
def api_ospf_preview():
    dev = req_device("router")
    cmds, warnings = _ospf_commands(dev, request.json or {})
    return jsonify({"commands": cmds, "warnings": warnings})


@app.route("/api/ospf/apply", methods=["POST"])
def api_ospf_apply():
    dev = req_device("router")
    cmds, warnings = _ospf_commands(dev, request.json or {})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/ospf/status")
def api_ospf_status():
    dev = req_device("router")
    sess = hub.session(dev)
    return jsonify({
        "neighbors": sess.run("show ip ospf neighbor", timeout=60),
        "interfaces": sess.run("show ip ospf interface brief", timeout=60),
        "routes": sess.run("show ip route ospf", timeout=60),
    })


# ---------------- USR / 3Com Total Control ----------------
# HiPer ARC (telnet CLI) owns PPP users/pools/sessions; the NMC (SNMPv1)
# owns slot inventory and every modem / timeslot's live state.

def _tc_nmc(dev):
    n = _in_use(hub.device_conf(dev)).get("nmc") or {}
    if not n.get("host"):
        return None
    return tcmod.NmcClient(n["host"], n.get("community") or "public",
                           n.get("write_community") or "private")


_tc_watches = {}       # device id -> (NMC settings, ModemWatch)
_tc_watch_lock = threading.Lock()


def _tc_watch(dev):
    nmc = _tc_nmc(dev)
    if nmc is None:
        return None
    conf = (nmc.host, nmc.community)
    with _tc_watch_lock:
        if _tc_watches.get(dev, (None,))[0] != conf:
            _tc_watches[dev] = (conf, tcmod.ModemWatch(nmc))
        return _tc_watches[dev][1]


def _tc_nmc_required(dev):
    nmc = _tc_nmc(dev)
    if nmc is None:
        raise ValidationError("no NMC address configured for this chassis "
                              "(Devices tab)")
    return nmc


@app.route("/api/tc/chassis")
def api_tc_chassis():
    """Slot inventory + power/fans/temperature from the NMC; the ARC's own
    `list chassis` and `show system` alongside (or instead, if no NMC)."""
    dev = req_device("tc")
    out = {"nmc": None, "nmc_error": None, "arc": None, "arc_error": None}
    nmc = _tc_nmc(dev)
    if nmc:
        try:
            out["nmc"] = tcmod.inventory(nmc)
        except tcmod.TcError as e:
            out["nmc_error"] = str(e)
    else:
        out["nmc_error"] = "no NMC address configured"
    try:
        sess = hub.session(dev)
        out["arc"] = {
            "system": tcmod.parse_kv(sess.run("show system", timeout=30)),
            "chassis": tcmod.parse_chassis(sess.run("list chassis", timeout=30)),
            "interfaces": tcmod.parse_interfaces(
                sess.run("list interfaces", timeout=45)),
        }
    except (tcmod.TcError, RouterError) as e:
        out["arc_error"] = str(e)
    return jsonify(out)


@app.route("/api/tc/modems")
def api_tc_modems():
    """Every modem channel + timeslot as the background reader last saw them
    (it starts here; the first round takes some seconds), with the ARC's
    connection table merged in (user / PPP / start time per slot:mod)."""
    dev = req_device("tc")
    out = {"modems": [], "spans": [], "connections": [], "total": 0,
           "nmc_error": None, "arc_error": None}
    try:
        out["connections"] = tcmod.parse_connections(
            hub.session(dev).run("list connections", timeout=45))
    except (tcmod.TcError, RouterError) as e:
        out["arc_error"] = str(e)
    watch = _tc_watch(dev)
    if watch:
        out.update(watch.view(hot=[c["slot"] * 1000 + c["mod"] for c in out["connections"]
                                   if c["slot"] and c["mod"]]))
    else:
        out["nmc_error"] = "no NMC address configured"
    byport = {(c["slot"], c["mod"]): c for c in out["connections"]}
    for m in out["modems"]:
        c = byport.get((m["slot"], m["channel"]))
        if c:
            m["arc"] = c
            m["user"] = m["user"] or c["user"]
    return jsonify(out)


@app.route("/api/tc/users")
def api_tc_users():
    dev = req_device("tc")
    sess = hub.session(dev)
    return jsonify({
        "users": tcmod.parse_users(sess.run("list users", timeout=45)),
        "sessions": tcmod.parse_sessions(sess.run("list sessions", timeout=30)),
        "pools": tcmod.parse_table(sess.run("list ip pools", timeout=30)),
    })


def _tc_apply(dev, cmds, save):
    sess = hub.session(dev)
    results, errors = sess.apply_config(cmds)
    if save and not errors:
        results.append({"command": "save all",
                        "output": sess.run("save all", timeout=90)})
    return jsonify({"ok": not errors, "commands": cmds + (["save all"] if save and not errors else []),
                    "results": results, "errors": errors})


@app.route("/api/tc/users", methods=["POST"])
def api_tc_users_post():
    dev = req_device("tc")
    b = request.json or {}
    cmds = tcmod.user_commands(b.get("action"), b.get("name"),
                               b.get("password"), b.get("types"))
    # disconnect is momentary; everything else is a table change to keep
    return _tc_apply(dev, cmds, save=b.get("action") != "disconnect")


@app.route("/api/tc/pools", methods=["POST"])
def api_tc_pools_post():
    dev = req_device("tc")
    b = request.json or {}
    cmds = tcmod.pool_commands(b.get("action"), b.get("name"),
                               b.get("start"), b.get("size"))
    return _tc_apply(dev, cmds, save=True)


@app.route("/api/tc/modem", methods=["POST"])
def api_tc_modem():
    """hangup = ARC drops the call, port stays up. reset = NMC software
    reset of that one DSP channel (for a wedged modem)."""
    dev = req_device("tc")
    b = request.json or {}
    slot, chan = int(b.get("slot", 0)), int(b.get("channel", 0))
    if b.get("action") == "hangup":
        r = _tc_apply(dev, tcmod.hangup_command(slot, chan), save=False)
        if _tc_watch(dev):
            _tc_watch(dev).modem_changed(slot, chan)
        return r
    if b.get("action") == "reset":
        tcmod.modem_reset(_tc_nmc_required(dev), slot, chan)
        _tc_watch(dev).modem_changed(slot, chan)
        return jsonify({"ok": True})
    return api_error("action must be hangup or reset", 400)


@app.route("/api/tc/timeslot", methods=["POST"])
def api_tc_timeslot():
    dev = req_device("tc")
    b = request.json or {}
    note = tcmod.ds0_command(_tc_nmc_required(dev), b.get("span_entity"),
                             b.get("ts"), b.get("action"))
    _tc_watch(dev).timeslot_changed(int(b["span_entity"]), int(b["ts"]))
    return jsonify({"ok": True, "note": note})


# Every setting of the chassis: the cards' over SNMP, the ARC's on its command
# line. router/tcsettings.py knows them all.

_tc_parts = {}         # NMC address -> what tcsettings.parts() found


def _tc_have(nmc, again=False):
    if again or nmc.host not in _tc_parts:
        _tc_parts[nmc.host] = tcsettings.parts(nmc)
    return _tc_parts[nmc.host]


@contextmanager
def _tc_quiet(dev):
    """The background modem reader waits while the NMC has work to do."""
    watch = _tc_watch(dev)
    if watch:
        watch.paused = True
    try:
        yield
    finally:
        if watch:
            watch.paused = False


@app.route("/api/tc/settings")
def api_tc_settings():
    """Without a page: which pages there are and the parts each is about."""
    dev = req_device("tc")
    page, inst = request.args.get("page"), request.args.get("inst", "")
    run = lambda c: hub.session(dev).run(c, timeout=45)          # noqa: E731
    if page in tcsettings.CATALOG:
        table = request.args.get("table")
        with _tc_quiet(dev):
            return jsonify(tcsettings.read_table(_tc_nmc_required(dev), page, inst, table) if table
                           else tcsettings.read(_tc_nmc_required(dev), page, inst))
    if page in tcsettings.ARC_LISTS:
        title, show, _, _ = tcsettings.ARC_LISTS[page]
        return jsonify({"title": title, "output": run(show), "add": tcsettings.list_fields(page),
                        "delete": tcsettings.list_fields(page, "delete")})
    if page:
        return jsonify(tcsettings.arc_read(run, page, inst))
    out = {"pages": [], "error": None}
    nmc = _tc_nmc(dev)
    if nmc:
        try:
            have = _tc_have(nmc, again=bool(request.args.get("fresh")))      # 12 s to ask
            for k, p in tcsettings.CATALOG.items():
                out["pages"].append({"id": k, "title": p["title"], "kind": "card",
                                     "parts": tcsettings.instances(k, have)})
        except tcmod.TcError as e:
            out["error"] = str(e)
    names = {}
    try:
        names["user"] = [u["name"] for u in tcmod.parse_users(run("list users"))]
        for key, cmd in (("ports", "list modem_groups"), ("lan", "list ip networks")):
            t = tcmod.parse_table(run(cmd))
            names[key] = [r[0] for r in t["rows"] if r and r[0]]
    except (tcmod.TcError, RouterError) as e:
        out["error"] = out["error"] or str(e)
    for k, (title, _, _) in tcsettings.ARC_PAGES.items():
        out["pages"].append({"id": k, "title": title, "kind": "arc",
                             "parts": [[n, n] for n in names.get(k, [])] if k in ("user", "ports", "lan") else [["", ""]]})
    for k, v in tcsettings.ARC_LISTS.items():
        out["pages"].append({"id": k, "title": v[0], "kind": "list", "parts": [["", ""]]})
    return jsonify(out)


@app.route("/api/tc/settings", methods=["POST"])
def api_tc_settings_post():
    """{page, insts: [..], set: {id: value}} -> what each part made of it.
    A card keeps the change until it restarts, unless saved after."""
    dev = req_device("tc")
    b = request.json or {}
    page, insts, changes = b.get("page"), b.get("insts") or [""], b.get("set") or {}
    if page in tcsettings.CATALOG:
        with _tc_quiet(dev):
            res = tcsettings.write(_tc_nmc_required(dev), page, insts, changes)
        return jsonify({"ok": all(r["ok"] for r in res), "results": res})
    cmds = tcsettings.arc_commands(page, insts[0], changes)
    sess = hub.session(dev)
    results, errors = sess.apply_config(cmds)
    kept = [] if errors else tcsettings.arc_unchanged(lambda c: sess.run(c, timeout=45), page, insts[0], changes)
    if not errors:
        errors += [{"command": n, "output": "the ARC said yes but still shows the old value"} for n in kept]
        if not sess.save_config():
            errors.append({"command": "save all", "output": "refused"})
    show = [re.sub(r"(_secret) .*", r"\1 ***", c) for c in cmds]
    return jsonify({"ok": not errors, "commands": show,
                    "errors": [{**e, "command": re.sub(r"(_secret) .*", r"\1 ***", e["command"])} for e in errors]})


@app.route("/api/tc/settings/action", methods=["POST"])
def api_tc_settings_action():
    """save | restore | factory | refresh | restart a card or a template."""
    dev = req_device("tc")
    b = request.json or {}
    nmc = _tc_nmc_required(dev)
    with _tc_quiet(dev):
        tcsettings.action(nmc, b.get("page"), str(b.get("inst", "")), b.get("action"))
    return jsonify({"ok": True})


@app.route("/api/tc/lists", methods=["POST"])
def api_tc_lists_post():
    dev = req_device("tc")
    b = request.json or {}
    return _tc_apply(dev, [tcsettings.list_command(b.get("list"), b.get("action"), b.get("values"))], save=True)


@app.route("/api/tc/clock", methods=["POST"])
def api_tc_clock():
    dev = req_device("tc")
    sess = hub.session(dev)
    with _tc_quiet(dev):
        tcsettings.set_clocks(lambda c: sess.run(c), _tc_nmc(dev))
    return jsonify({"ok": True})


@app.route("/api/tc/save", methods=["POST"])
def api_tc_save():
    """ARC `save all` + NMC saveToNvram (its per-slot config cache)."""
    dev = req_device("tc")
    out = {"arc": None, "nmc": None}
    out["arc"] = hub.session(dev).save_config()
    nmc = _tc_nmc(dev)
    if nmc:
        watch = _tc_watch(dev)
        watch.paused = True
        try:
            tcmod.nmc_save(nmc)
            out["nmc"] = True
        except tcmod.TcError as e:
            out["nmc"] = str(e)
        finally:
            watch.paused = False
    bad = ([] if out["arc"] else ["the HiPer ARC refused"]) + (
        [out["nmc"]] if isinstance(out["nmc"], str) else [])
    return jsonify({**out, "ok": not bad, "error": "; ".join(bad)})


# ---------------- link state / events ----------------

@app.route("/api/linkstate")
def api_linkstate():
    """One cheap command per poll; diffs against the previous sample so
    the dashboard can react to a cable being pulled instead of showing
    whatever was true when the page loaded."""
    dev = req_device()
    since = int(request.values.get("since", 0))
    try:
        brief = hub.session(dev).run("show ip interface brief", timeout=45)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e),
                        **_links.snapshot(dev, since)})
    state, new = _links.update(dev, brief)
    snap = _links.snapshot(dev, since)
    return jsonify({"ok": True, "interfaces": state,
                    "events": snap["events"], "cursor": snap["cursor"]})


@app.route("/api/linkstate/events")
def api_linkstate_events():
    """Every device's events, newest first — for the dashboard panel."""
    snap = _links.snapshot(None, int(request.values.get("since", 0)))
    names = {d["id"]: d.get("name", d["id"])
             for d in load_settings().get("devices", [])}
    for e in snap["events"]:
        e["device_name"] = names.get(e["device"], e["device"])
    snap["events"] = list(reversed(snap["events"]))
    return jsonify(snap)


@app.route("/api/linkstate/clear", methods=["POST"])
def api_linkstate_clear():
    _links.clear_events()
    return jsonify({"ok": True})


# ---------------- DNS server ----------------

@app.route("/api/dns")
def api_dns():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    dns = dict(parsed.get("dns") or {})
    # which addresses this router answers on, so the UI can tell the
    # operator what to hand out as "the DNS server"
    addrs = []
    for i in parsed["interfaces"]:
        ip = (i.get("ip") or {}).get("address")
        if ip and ip != "dhcp":
            addrs.append({"interface": i["name"], "ip": ip})
    return jsonify({"dns": dns, "addresses": addrs,
                    "interfaces": [i["name"] for i in parsed["interfaces"]]})


@app.route("/api/dns/apply", methods=["POST"])
def api_dns_apply():
    dev = req_device("router")
    body = request.json or {}
    parsed = parsed_or_refresh(dev)
    cmds, warnings = dnsmod.generate_dns_commands(parsed.get("dns"), body)
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/dns/hosts", methods=["POST"])
def api_dns_hosts():
    """Add/update/delete `ip host` records, or bulk-import a paste."""
    dev = req_device("router")
    body = request.json or {}
    parsed = parsed_or_refresh(dev)
    cur = (parsed.get("dns") or {}).get("hosts", [])
    if body.get("text") is not None:
        hosts = dnsmod.hosts_from_text(
            body["text"], (parsed.get("dns") or {}).get("domain"))
    else:
        hosts = body.get("hosts") or []
    cmds, warnings = dnsmod.generate_host_commands(
        cur, hosts, replace=bool(body.get("replace")))
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings,
                        "parsed": hosts})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/dns/hosts/from-directory", methods=["POST"])
def api_dns_hosts_from_directory():
    """Turn the show phone directory into DNS records — every extension
    that has a name becomes <name>.<domain> pointing at the router that
    serves it (the phones themselves are DHCP, so the useful record is
    the switchboard address)."""
    dev = req_device("router")
    body = request.json or {}
    target = (body.get("ip") or "").strip()
    if not target:
        return api_error("need the IP these names should resolve to", 400)
    parsed = parsed_or_refresh(dev)
    domain = (parsed.get("dns") or {}).get("domain")
    hosts = []
    for e in _load_directory():
        label = re.sub(r"[^A-Za-z0-9-]+", "-",
                       f"{e.get('first','')} {e.get('last','')}".strip()
                       ).strip("-").lower()
        if not label:
            continue
        hosts.append({"name": dnsmod._qualify(label, domain), "ips": [target]})
    cmds, warnings = dnsmod.generate_host_commands(
        (parsed.get("dns") or {}).get("hosts", []), hosts)
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings,
                        "count": len(hosts)})
    results, errors = hub.session(dev).apply_config(cmds, timeout=60)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/dns/lookup", methods=["POST"])
def api_dns_lookup():
    """Ask the router itself to resolve a name — proves the server works
    from the inside, including its own host table."""
    dev = req_device("router")
    name = (request.json or {}).get("name", "").strip()
    if not re.match(r"^[A-Za-z0-9._-]{1,253}$", name):
        return api_error("bad name to look up", 400)
    sess = hub.session(dev)
    return jsonify({
        "ping": sess.run(f"ping {name} repeat 1", timeout=60),
        "hosts": sess.run("show hosts", timeout=60),
    })


# ---------------- phone system (Asterisk on this machine) ----------------
_pbx = pbxmod.Pbx(os.path.join(DATA_DIR, "pbx.json"),
                  pbxmod.Asterisk(os.environ.get("RETRO_SDWAN_ASTERISK") or "/opt/asterisk"))


def _pbx_log(what):
    print(f"[phones] {g.user['name'] if g.user else 'someone'} {what}", flush=True)


@app.route("/api/pbx")
def api_pbx():
    st = _pbx.status()
    st["kinds"] = pbxmod.KINDS
    # what to type into a phone: an address, because most can't look up our name
    st["server"] = load_settings()["app_host"] or (
        _our_address(st["trunks"][0]["host"]) if st["trunks"] else request.host.rsplit(":", 1)[0])
    st["devices"] = [{"id": d["id"], "name": d["name"], "host": _dev_host(d)}
                     for d in load_settings()["devices"] if d.get("role") == "router"]
    return jsonify(st)


def _pbx_new_passwords(lines):
    """Phones made just now, with what to type into them. Shown once per request."""
    return [{"ext": l["ext"], "name": l["name"], "password": l["password"]} for l in lines if l["kind"] == "phone"]


@app.route("/api/pbx/lines", methods=["POST", "DELETE"])
def api_pbx_lines():
    """POST {numbers, ..} adds, POST {ext, ..} changes, DELETE {exts} removes."""
    b = request.json or {}
    if request.method == "DELETE":
        exts = b.get("exts") or []
        _pbx.remove_lines(exts)
        _pbx_log(f"removed {auditmod.ranges(exts)}")
        return jsonify({"ok": True})
    f = {k: b[k] for k in ("name", "kind", "note", "password", "off", "new_password", "secs", "then",
                            "airport", "words", "voice", "pitch", "pace", "style", "own") if k in b}
    if b.get("ext"):
        make = f.get("new_password")
        if b.get("new_ext"):
            f["ext"] = b["new_ext"]
        line = _pbx.edit_line(b["ext"], **f)
        _pbx_log(f"changed {b['ext']}")
        # a new number is also a new user name for the phone
        return jsonify({"ok": True, "phones": _pbx_new_passwords([line]) if make or line["ext"] != b["ext"] else []})
    f.pop("new_password", None)
    lines = _pbx.add_lines(b.get("numbers"), **f)
    _pbx_log(f"added {auditmod.ranges([l['ext'] for l in lines])}")
    return jsonify({"ok": True, "added": len(lines), "phones": _pbx_new_passwords(lines)})


@app.route("/api/pbx/lines/<ext>/password")
def api_pbx_password(ext):
    """To type into the phone again."""
    line = next((l for l in _pbx.read()["lines"] if l["ext"] == ext and l["kind"] == "phone"), None)
    if not line:
        return api_error(f"{ext} isn't a phone", 404)
    return jsonify({"phones": _pbx_new_passwords([line])})


@app.route("/api/pbx/setup", methods=["POST"])
def api_pbx_setup():
    """{routes, trunks, networks}: each one given replaces the whole list."""
    parts = {k: v for k, v in (request.json or {}).items() if k in ("routes", "trunks", "networks") and isinstance(v, list)}
    _pbx.setup(**parts)
    _pbx_log("changed the " + " and ".join({"trunks": "routers"}.get(k, k) for k in parts))
    return jsonify({"ok": True})


@app.route("/api/pbx/<any(groups, menus, boxes):what>", methods=["POST", "DELETE"])
def api_pbx_flow(what):
    """POST {old, item} adds (old is null) or changes one, DELETE {which} removes it."""
    b = request.json or {}
    name = {"groups": "group", "menus": "menu", "boxes": "mailbox"}[what]
    if request.method == "DELETE":
        _pbx.drop(what, str(b.get("which")))
        _pbx_log(f"removed {name} {b.get('which')}")
        return jsonify({"ok": True})
    item = dict(b.get("item") or {})
    if isinstance(item.get("members"), str):
        item["members"] = auditmod.parse_numbers(item["members"])
    got = _pbx.put(what, b.get("old") or None, item, zone=b.get("zone"))
    _pbx_log(f"saved {name} {got[_pbx.KEY[what]]}")
    return jsonify({"ok": True})


def _wav(path):
    if not os.path.exists(path):
        return api_error("there is nothing to hear", 404)
    return send_file(path, mimetype="audio/wav", max_age=0)


@app.route("/api/pbx/greetings", methods=["POST", "DELETE"])
def api_pbx_greetings():
    """POST {id, name, text, audio: base64 WAV} or {.., recorded: true} for what a phone just recorded."""
    b = request.json or {}
    if request.method == "DELETE":
        _pbx.drop_greeting(str(b.get("id")))
        _pbx_log(f"removed greeting {b.get('id')}")
        return jsonify({"ok": True})
    audio = pbxaudio.decode(b["audio"]) if b.get("audio") else None
    if b.get("recorded"):
        try:
            with open(_pbx.greetings.taken, "rb") as f:
                audio = f.read()
        except OSError:
            raise ValidationError("there is no recording")
    gid = _pbx.save_greeting(b.get("id") or None, b.get("name"), b.get("text") or "", audio)
    _pbx_log(f"saved greeting {gid}")
    return jsonify({"ok": True, "id": gid})


@app.route("/api/pbx/greetings/<gid>")
def api_pbx_greeting(gid):
    return _wav(_pbx.greetings.taken if gid == "recording" else _pbx.greetings.path(gid))


@app.route("/api/pbx/say", methods=["POST"])
def api_pbx_say():
    """{text} -> the voice saying it, as a WAV"""
    return send_file(io.BytesIO(_pbx.speaker.say((request.json or {}).get("text"))), mimetype="audio/wav")


@app.route("/api/pbx/clock/sample", methods=["POST"])
def api_pbx_clock_sample():
    """{voice, pitch, pace, words, style, own} -> how a time and temperature line would sound"""
    b, line = request.json or {}, {}
    timetemp.clean(line, {k: b.get(k) for k in ("voice", "pitch", "pace", "words", "style", "own")}, callflow.text, callflow.zone)
    return send_file(io.BytesIO(timetemp.sample(_pbx.speaker, line["voice"], line["pitch"], line["pace"], line["words"],
                                                line["style"], _pbx.own if line["own"] else None)),
                     mimetype="audio/wav")


@app.route("/api/pbx/clock/own", methods=["GET", "POST"])
def api_pbx_clock_own():
    """?style=&words= What to record for the time and temperature line, and what there is.
    POST a WAV of the whole list, read in one go."""
    style, words = request.args.get("style"), " ".join((request.args.get("words") or "").split())
    if request.method == "POST":
        try:
            n = _pbx.own.put_all(style, words, request.get_data())
        except ValidationError as e:
            print(f"[clock] recording refused: {e}", flush=True)
            raise
        _pbx_log(f"recorded {n} pieces for the time and temperature line")
    return jsonify({"pieces": [{"id": p, "say": words if p == "words" else ownvoice.SAY[p], "names": ownvoice.names(p, words),
                                "secs": _pbx.own.secs(p, words)} for p in ownvoice.pieces(style, words)]})


@app.route("/api/pbx/clock/own/<piece>", methods=["GET", "POST", "DELETE"])
def api_pbx_clock_piece(piece):
    """?words= One of them. POST a WAV."""
    words = " ".join((request.args.get("words") or "").split())
    if request.method == "GET":
        return send_file(io.BytesIO(timetemp.wav(_pbx.own.get(piece, words))), mimetype="audio/wav")
    if request.method == "POST":
        _pbx.own.put(piece, words, request.get_data())
    else:
        _pbx.own.remove(piece, words)
    return jsonify({"secs": _pbx.own.secs(piece, words)})


@app.route("/api/pbx/record", methods=["GET", "POST"])
def api_pbx_record():
    """POST {number} rings that phone to record a greeting, GET says how far it is."""
    if request.method == "POST":
        _pbx.record((request.json or {}).get("number"))
    return jsonify(_pbx.recording())


@app.route("/api/pbx/boxes/<box>/messages")
def api_pbx_messages(box):
    return jsonify({"messages": _pbx.mail.messages(box)})


@app.route("/api/pbx/boxes/<box>/messages/<mid>", methods=["GET", "POST", "DELETE"])
def api_pbx_message(box, mid):
    """GET plays it, POST marks it heard, DELETE removes it."""
    if request.method == "GET":
        return _wav(_pbx.mail.audio(box, mid))
    if request.method == "POST":
        _pbx.mail.heard(box, mid)
    else:
        _pbx.mail.remove(box, mid)
        _pbx_log(f"deleted a message in mailbox {box}")
    return jsonify({"ok": True})


@app.route("/api/pbx/where")
def api_pbx_where():
    return jsonify(_pbx.where(request.args.get("number"), request.args.get("from") or "phones"))


def _pbx_router(tid, fresh=False):
    """-> (trunk, device, the router's config as the call audit sees it, our address there)"""
    t = next((t for t in _pbx.read()["trunks"] if t["id"] == tid), None)
    if not t:
        raise ValidationError("unknown router")
    if not t["device"]:
        raise ValidationError(f"{t['name']} isn't tied to a device here, so its dial peers can't be read")
    dev = t["device"]
    hub.device_conf(dev)
    if fresh:
        refresh_state(dev)
    else:
        parsed_or_refresh(dev)
    return t, dev, auditmod.Node(dev, t["name"], hub.dev_state(dev)["raw_config"]), _our_address(t["host"])


@app.route("/api/pbx/reach", methods=["GET", "POST"])
def api_pbx_reach():
    """Does a router send our lines here? POST {trunk, preview} makes it."""
    numbers = pbxmod.numbers(_pbx.read())
    if request.method == "GET":
        t, _, node, us = _pbx_router(request.args.get("trunk"))
        cmds, stuck = pbxmod.peer_commands(node, numbers, us)
        return jsonify({"trunk": t["id"], "name": t["name"], "us": us, "lines": pbxmod.reach(node, numbers, us),
                        "commands": cmds, "stuck": stuck})
    b = request.json or {}
    t, dev, node, us = _pbx_router(b.get("trunk"), fresh=True)
    cmds, stuck = pbxmod.peer_commands(node, numbers, us)
    if b.get("preview") or not cmds:
        return jsonify({"commands": cmds, "stuck": stuck})
    if cmds != b.get("commands"):
        return api_error("the router's config changed since you looked, press the button again", 409)
    _backups.save(dev, node.raw, keep=int(load_settings()["backups"]["keep"]))
    _, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    saved = bool(b.get("save")) and not errors and hub.session(dev).save_config()
    _pbx_log(f"changed the dial peers on {t['name']}")
    return jsonify({"ok": not errors, "commands": cmds, "errors": errors, "saved": bool(saved)})


# ---------------- unified routing (static / EIGRP / RIP / BGP) ----------

@app.route("/api/routing")
def api_routing():
    """Everything the Routing tab needs: parsed config for every protocol
    plus the interface list."""
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    ifnames = [i["name"] for i in parsed["interfaces"]
               if not i["name"].startswith(("Async", "Group-Async"))]
    return jsonify({
        "static_routes": parsed.get("static_routes", []),
        "ospf": parsed.get("ospf", []),
        "eigrp": parsed.get("eigrp", []),
        "rip": parsed.get("rip"),
        "bgp": parsed.get("bgp"),
        "interfaces": ifnames,
    })


@app.route("/api/routing/table")
def api_routing_table():
    """The live routing table, parsed into per-protocol groups."""
    dev = req_device("router")
    sess = hub.session(dev)
    raw = sess.run("show ip route", timeout=90)
    routes = routingmod.parse_route_table(raw)
    groups = {}
    for r in routes:
        groups.setdefault(r["group"], []).append(r)
    return jsonify({
        "groups": groups,
        "route_table": raw,
        "protocols": sess.run("show ip protocols", timeout=60),
    })


@app.route("/api/routing/metrics")
def api_routing_metrics():
    """Effective per-interface routing inputs: bandwidth, delay, OSPF cost.

    These are the tuning knobs — lengthen a path's delay or cost and
    traffic prefers the other one, no cable-pulling required.
    """
    dev = req_device("router")
    sess = hub.session(dev)
    metrics = routingmod.parse_interface_metrics(
        sess.run("show interfaces", timeout=90))
    costs = routingmod.parse_ospf_costs(
        sess.run("show ip ospf interface brief", timeout=60))
    parsed = parsed_or_refresh(dev)
    rows = []
    for i in parsed["interfaces"]:
        m = metrics.get(i["name"])
        if not m:
            continue
        if i["name"].startswith(("Async", "Group-Async", "NVI", "Null")):
            continue
        rows.append({
            "interface": i["name"],
            "ip": (i.get("ip") or {}).get("address"),
            "description": i.get("description"),
            "shutdown": i.get("shutdown"),
            "oper": m.get("oper"),
            "bandwidth_kbit": m.get("bandwidth_kbit"),
            "delay_usec": m.get("delay_usec"),
            "ospf_cost": costs.get(i["name"]),
            "ospf": i["name"] in costs,
        })
    return jsonify({"interfaces": rows})


@app.route("/api/routing/metrics", methods=["POST"])
def api_routing_metrics_set():
    dev = req_device("router")
    body = request.json or {}
    cmds, warnings = routingmod.interface_metric_commands(
        body.get("interface"), body)
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/routing/static", methods=["POST"])
def api_routing_static():
    dev = req_device("router")
    body = request.json or {}
    routes = body.get("routes") or [body.get("route", {})]
    cmds = [routingmod.static_route_command(r, delete=bool(r.get("delete")))
            for r in routes if r]
    if body.get("preview"):
        return jsonify({"commands": cmds})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


def _proto_apply(dev, kind, desired, gen):
    parsed = parsed_or_refresh(dev)
    if kind == "eigrp":
        cur = next((p for p in parsed["eigrp"]
                    if str(p["asn"]) == str(desired.get("asn"))), None)
    elif kind == "rip":
        cur = parsed.get("rip")
    else:  # bgp
        cur = parsed.get("bgp")
        if cur and str(cur.get("asn")) != str(desired.get("asn")):
            cur = None
    return gen(cur, desired)


@app.route("/api/routing/<kind>", methods=["POST"])
def api_routing_proto(kind):
    gens = {"eigrp": routingmod.generate_eigrp_commands,
            "rip": routingmod.generate_rip_commands,
            "bgp": routingmod.generate_bgp_commands}
    if kind not in gens:
        return api_error(f"unknown protocol {kind!r}", 404)
    dev = req_device("router")
    body = request.json or {}
    cmds, warnings = _proto_apply(dev, kind, body, gens[kind])
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


# ---------------- switch ports / PoE / VLANs ----------------

@app.route("/api/switch/overview")
def api_switch_overview():
    dev = req_device("switch")
    sess = hub.session(dev)
    status = switchmod.parse_interface_status(
        sess.run("show interface status", timeout=90))
    poe = switchmod.parse_power_inline(
        sess.run("show power inline", timeout=60))
    vlans = switchmod.parse_vlan_brief(
        sess.run("show vlan brief", timeout=60))
    cdp = switchmod.parse_cdp_all(
        sess.run("show cdp neighbors detail", timeout=60))
    ports = switchmod.merge_ports(status, poe)
    for p in ports:
        p["neighbor"] = cdp.get(p["port"])
    return jsonify({"ports": ports, "vlans": vlans,
                    "port_shut": load_settings()["port_shut"]})


@app.route("/api/interfaces")
def api_interfaces():
    """Router hardware view: physical/logical interfaces + T1 controllers
    with live oper state, for the dashboard tiles."""
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    sess = hub.session(dev)
    brief = {}
    for line in sess.run("show ip interface brief", timeout=60).splitlines():
        parts = line.split()
        if len(parts) >= 6 and parts[0][0].isalpha():
            brief[parts[0]] = {"oper": parts[-1], "admin": parts[-2],
                               "live_ip": parts[1]
                               if parts[1] != "unassigned" else None}
    out = []
    for i in parsed["interfaces"]:
        n = i["name"]
        if n.startswith(("Async", "Group-Async", "NVI")):
            continue
        kind = ("loopback" if n.startswith("Loopback")
                else "serial" if n.startswith("Serial")
                else "vlan" if n.startswith("Vlan") else "eth")
        b = brief.get(n, {})
        out.append({"name": n, "kind": kind,
                    "ip": i.get("ip"), "unnumbered": i.get("ip_unnumbered"),
                    "live_ip": b.get("live_ip"),
                    "description": i.get("description"),
                    "shutdown": i.get("shutdown", False),
                    "oper": b.get("oper", "?")})
    t1s = []
    for c in parsed["controllers"]:
        state = sess.run(f"show controllers {c['type']} {c['id']} | include is ",
                         timeout=30)
        up = " is up" in state
        t1s.append({"id": c["id"], "type": c["type"], "up": up,
                    "pri": bool(c.get("pri_group")),
                    "data_groups": len(c.get("channel_groups", []))})
    return jsonify({"interfaces": out, "controllers": t1s, "port_shut": load_settings()["port_shut"]})


# ---------------- dashboard: interface status + traffic ----------------

_traffic = trafficmod.TrafficTracker()
_history = historymod.History(os.path.join(DATA_DIR, "history.sqlite"))
_snmp_notes = {}     # device -> why SNMP isn't being used for it right now


@app.route("/api/traffic")
def api_traffic():
    """Live interface status and bit rates for the dashboard. The device is
    polled at most every few seconds however many browsers are watching;
    `since` returns only history newer than what the client already holds."""
    dev = req_device()
    since = float(request.values.get("since") or 0)
    res = _poll_traffic(dev)
    return jsonify({**res, "device": dev, "snmp_note": _snmp_notes.get(dev),
                    "alerts": trafficmod.alerts_for(res["interfaces"]),
                    "drops_recent": _recent_drops([dev]),
                    "interval_sec": load_settings()["traffic"]["interval_sec"],
                    "history": _traffic.history(dev, since)})


def _snmp_target(conf):
    snmp = conf.get("snmp") or {}
    host = (snmp.get("host") or (conf.get("ssh") or {}).get("host")
            or (conf.get("telnet") or {}).get("host"))
    return host, int(snmp.get("port") or 161)


def _poll_traffic(dev, background=False):
    """Read one device's interfaces (at most every 3 s, however many
    browsers ask), feed the tracker and store the rates. Raises if the
    device can't be read.

    SNMP when the device has a community ("poll": auto or snmp), else the
    CLI. In auto mode a device whose SNMP doesn't answer (not yet in the
    access list, wrong community) falls back to the CLI — but only for a
    dashboard someone is looking at: background polls never log in."""
    res = _traffic.cached(dev, max_age=3)
    if res is not None:
        return res
    conf = _in_use(hub.device_conf(dev))
    if conf.get("role") == "tc":
        raise ValidationError("the Total Control's traffic isn't read here — "
                              "see its Chassis tab")
    mon = load_settings()["monitoring"]
    method = conf.get("poll") or "auto"
    community = conf.get("snmp_community")
    if method != "cli" and community:
        host, port = _snmp_target(conf)
        try:
            ifaces, sysinfo = snmpmod.poll_interfaces(
                host, community, port, timeout=float(mon.get("snmp_timeout", 2)),
                retries=int(mon.get("snmp_retries", 1)))
        except (snmpmod.SnmpError, OSError) as e:
            _snmp_notes[dev] = f"SNMP to {host}: {e}"
            if method == "snmp":
                raise RouterError(f"SNMP to {host}: {e}")
            if background:
                raise trafficmod.Skip()
        else:
            _snmp_notes.pop(dev, None)
            res = _traffic.ingest(dev, ifaces, meta={"source": "snmp", "sys": sysinfo})
            _history.record(dev, res)
            return res
    elif method == "snmp":
        raise RouterError("set to poll by SNMP, but no SNMP community is configured")
    if background:
        raise trafficmod.Skip()
    sess = hub.session(dev)
    text = sess.run(trafficmod.FILTERED_CMD, timeout=120)
    if "line protocol" not in text:
        text = sess.run(trafficmod.FULL_CMD, timeout=240)
    res = _traffic.ingest(dev, trafficmod.parse_show_interfaces(text),
                          meta={"source": "cli"})
    _history.record(dev, res)
    return res


_fleet = trafficmod.Fleet(_traffic, _poll_traffic)


class Collector:
    """Background collection: polls every SNMP device each interval and
    stores the rates, whether or not anyone has a dashboard open."""

    def __init__(self):
        self.last_run = None
        self.last_took = None
        self._thread = threading.Thread(target=self._loop, name="collector", daemon=True)

    def start(self):
        self._thread.start()

    def _loop(self):
        while True:
            s = load_settings()
            mon = s["monitoring"]
            interval = max(15, int(mon.get("interval_sec", 60)))
            t0 = time.time()
            if mon.get("background", True) and not _twin.quiet():
                _history.retention.update({k: mon[k] for k in
                                           ("raw_hours", "min5_days", "hour_days") if k in mon})
                try:
                    _fleet.refresh([d["id"] for d in ios_devices(s)], max_age=interval - 2,
                                   wait=interval, background=True)
                    _history.prune()
                except Exception as e:
                    print(f"[collector] {e}", flush=True)
                self.last_run, self.last_took = t0, round(time.time() - t0, 1)
            time.sleep(max(1.0, interval - (time.time() - t0)))


_collector = Collector()


_RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400,
           "30d": 30 * 86400, "1y": 365 * 86400}


@app.route("/api/history")
def api_history():
    """Stored traffic: one device's interface, or its total (if=_total).
    range: 1h 6h 24h 7d 30d 1y.
    metric=drops: dropped packets per second instead of bits per second."""
    span = _RANGES.get(request.values.get("range", "6h"), 6 * 3600)
    end = time.time()
    start = end - span
    pre = historymod.DROPS if request.values.get("metric") == "drops" else ""
    step, points = _history.query(req_device(),
                                  pre + (request.values.get("if") or historymod.TOTAL),
                                  start, end)
    return jsonify({"step": step, "start": start, "end": end, "points": points})


@app.route("/api/monitoring")
def api_monitoring():
    """How every device is being read, and what needs attention, from the
    latest polls. Never polls anything itself."""
    s = load_settings()
    ids = [d["id"] for d in ios_devices(s)]
    mon = s["monitoring"]
    snap = _fleet.snapshot(ids, stale_after=max(180, 4 * mon.get("interval_sec", 60)))
    devices = []
    for d in ios_devices(s):
        st = snap[d["id"]]
        devices.append({"id": d["id"], "name": d.get("name"), "role": d.get("role", "router"),
                        "snmp": bool(d.get("snmp_community")),
                        "snmp_note": _snmp_notes.get(d["id"]),
                        **{k: st[k] for k in ("health", "alerts", "source", "polled_at",
                                              "error", "stale")}})
    return jsonify({"devices": devices,
                    "collector": {"background": mon.get("background", True),
                                  "interval_sec": mon.get("interval_sec", 60),
                                  "last_run": _collector.last_run,
                                  "last_took": _collector.last_took}})


_recent_cache = {"at": 0.0, "key": None, "rows": []}


def _recent_drops(ids, window=3600):
    """Ports that dropped packets in the last hour, from stored history (a burst between two polls must not vanish a poll later).
    Cached for 20 s."""
    now = time.time()
    c = _recent_cache
    if c["key"] != tuple(ids) or now - c["at"] > 20:
        c.update(at=now, key=tuple(ids), rows=_history.recent_drops(ids, now - window, now))
    return c["rows"]


def _unifi_client():
    u = load_settings().get("unifi") or {}
    if not (u.get("url") and u.get("username") and u.get("password")):
        return None
    c = unifimod.UnifiClient(u["url"], u["username"], u["password"],
                             u.get("site", "default"))
    c.login()
    return c


@app.route("/api/unifi/config", methods=["GET", "POST"])
def api_unifi_config():
    s = load_settings()
    if request.method == "GET":
        u = dict(s.get("unifi") or {})
        u["password_set"] = bool(u.pop("password", None))
        return jsonify(u)
    body = request.json or {}
    cfg = {"url": (body.get("url") or "").strip(),
           "username": (body.get("username") or "").strip(),
           "site": (body.get("site") or "default").strip()}
    cfg["password"] = body.get("password") or \
        (s.get("unifi") or {}).get("password", "")
    s["unifi"] = cfg
    save_settings(s)
    # prove the credentials right away
    try:
        c = _unifi_client()
        n = len(c.devices()) if c else 0
        return jsonify({"ok": True, "devices": n, "site": c.site if c else None})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/unifi/overview")
def api_unifi_overview():
    try:
        c = _unifi_client()
    except Exception as e:
        return jsonify({"configured": True, "error": str(e)})
    if c is None:
        return jsonify({"configured": False})
    devices = unifimod.summarize_devices(c.devices())
    clients = c.clients()
    try:
        networks = [{"id": n.get("_id"), "name": n.get("name")}
                    for n in c.networks() if n.get("purpose") != "wan"]
    except Exception:
        networks = []
    return jsonify({
        "configured": True,
        "devices": devices,
        "networks": networks,
        "clients": [{
            "name": x.get("name") or x.get("hostname") or x.get("mac"),
            "ip": x.get("ip"), "mac": x.get("mac"),
            "wired": bool(x.get("is_wired")),
            "network": x.get("network"),
            "sw_mac": x.get("sw_mac"),
            "sw_port": x.get("sw_port"),
            "essid": x.get("essid"),
            "blocked": bool(x.get("blocked")),
            "oui": x.get("oui") or "",   # controller's own MAC registry
        } for x in clients],
    })


@app.route("/api/unifi/networks")
def api_unifi_networks():
    """Read-only UniFi config browsing: networks/VLANs, WLANs, firewall
    rules (classic + v2 traffic rules where present), port forwards."""
    try:
        c = _unifi_client()
        if c is None:
            return jsonify({"configured": False})
        nets = [{
            "name": n.get("name"), "purpose": n.get("purpose"),
            "vlan": n.get("vlan") if n.get("vlan_enabled") or n.get("vlan")
            else None,
            "subnet": n.get("ip_subnet"),
            "dhcp": bool(n.get("dhcpd_enabled")),
            "dhcp_range": (f"{n.get('dhcpd_start')} - {n.get('dhcpd_stop')}"
                           if n.get("dhcpd_enabled") and n.get("dhcpd_start")
                           else ""),
            "enabled": n.get("enabled", True),
        } for n in c.networks()]
        netname = {n.get("_id"): n.get("name") for n in c.networks()}
        wlans = [{
            "ssid": w.get("name"), "enabled": w.get("enabled"),
            "security": w.get("security"),
            "network": netname.get(w.get("networkconf_id"), ""),
            "guest": bool(w.get("is_guest")),
            "hidden": bool(w.get("hide_ssid")),
        } for w in c.wlans()]
        groups = {g.get("_id"): g.get("name") for g in c.firewall_groups()}

        def side(rule, pfx):
            g = [groups.get(x, "?") for x in
                 rule.get(f"{pfx}_firewallgroup_ids") or []]
            return ", ".join(g) or rule.get(f"{pfx}_address") or "any"
        rules = [{
            "ruleset": r.get("ruleset"), "index": r.get("rule_index"),
            "name": r.get("name"), "action": r.get("action"),
            "enabled": r.get("enabled"),
            "src": side(r, "src"), "dst": side(r, "dst"),
            "proto": r.get("protocol") or "all",
            "dst_port": r.get("dst_port") or "",
        } for r in sorted(c.firewall_rules(),
                          key=lambda r: (r.get("ruleset") or "",
                                         r.get("rule_index") or 0))]
        pf = [{
            "name": p.get("name"), "enabled": p.get("enabled"),
            "proto": p.get("proto"), "dst_port": p.get("dst_port"),
            "fwd": f"{p.get('fwd')}:{p.get('fwd_port')}",
        } for p in c.port_forwards()]
        traffic = []
        try:
            traffic = [{
                "name": t.get("description") or t.get("name"),
                "action": t.get("action"), "enabled": t.get("enabled"),
            } for t in c.traffic_rules()]
        except Exception:
            pass   # older controller / surface moved — strictly optional
        policies = []
        try:
            zones = {z.get("_id"): z.get("name")
                     for z in c.firewall_zones()}
            policies = [{
                "name": p.get("name"),
                "action": p.get("action"),
                "enabled": p.get("enabled"),
                "src": zones.get((p.get("source") or {}).get("zone_id"), "?"),
                "dst": zones.get((p.get("destination") or {})
                                 .get("zone_id"), "?"),
                "index": p.get("index"),
                "predefined": bool(p.get("predefined")),
            } for p in c.firewall_policies()]
        except Exception:
            pass   # v2 zone firewall absent on older controllers
        return jsonify({"configured": True, "networks": nets, "wlans": wlans,
                        "firewall_rules": rules, "port_forwards": pf,
                        "traffic_rules": traffic,
                        "firewall_policies": policies})
    except Exception as e:
        return jsonify({"configured": True, "error": str(e)})


@app.route("/api/unifi/cmd", methods=["POST"])
def api_unifi_cmd():
    """The safe write trio: block/unblock a client, locate (blink LED),
    soft-restart a device. Nothing here can take a network down."""
    body = request.json or {}
    action = body.get("action")
    mac = body.get("mac", "")
    try:
        c = _unifi_client()
        if c is None:
            return jsonify({"ok": False, "error": "UniFi not configured"})
        if action == "block":
            c.block_client(mac, True)
        elif action == "unblock":
            c.block_client(mac, False)
        elif action in ("locate", "unlocate"):
            c.locate(mac, action == "locate")
        elif action == "restart":
            c.restart_device(mac)
        else:
            return jsonify({"ok": False, "error": f"unknown action {action!r}"})
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/capture/status")
def api_capture_status():
    st = capmod.status()
    return jsonify({
        "engine": st,
        "interfaces": capmod.list_interfaces(),
        **_capture.snapshot(int(request.values.get("cursor", 0))),
    })


@app.route("/api/capture/remote", methods=["POST"])
def api_capture_remote():
    """Remote capture without walking to the gear: tell a Catalyst to
    ERSPAN a port to this PC, then decode the GRE stream locally. Stopping
    the capture (or a timeout) tears the switch session down too."""
    body = request.json or {}
    dev = body.get("device") or hub.default_id("switch")
    source = (body.get("source") or "").strip()
    if not re.match(r"^(?:[A-Za-z]+[\d/]+|vlan\s*\d+)$", source, re.I):
        return jsonify({"ok": False,
                        "error": "source must be an interface (Gi1/0/12) "
                                 "or 'vlan 20'"})
    iface = body.get("iface") or ""
    seconds = min(int(body.get("seconds") or 300), 3600)
    sess = hub.session(dev)
    # our address as the switch sees us, and the switch's own source ip
    # ssh sessions run over a pty and can't report a socket address, so
    # fall back to this machine's routable LAN address (the one the switch
    # would reach us on anyway)
    dest_ip = body.get("dest_ip")
    if not dest_ip and hasattr(sess.transport, "local_ip"):
        dest_ip = sess.transport.local_ip()
    if not dest_ip:
        dest_ip = _lan_ip()
    if not dest_ip:
        return jsonify({"ok": False, "error": "can't determine this PC's IP "
                                              "as seen by the switch"})
    origin_ip = body.get("origin_ip")
    if not origin_ip:
        for line in sess.run("show ip interface brief", timeout=60).splitlines():
            p = line.split()
            if len(p) >= 6 and p[0].lower().startswith("vlan") \
                    and p[1] != "unassigned":
                origin_ip = p[1]
                break
    if not origin_ip:
        return jsonify({"ok": False, "error": "switch has no routed SVI to "
                                              "source ERSPAN from"})
    erspan_id = int(body.get("erspan_id") or 66)
    cmds = capmod.erspan_source_commands(
        source, body.get("direction", "both"), dest_ip, origin_ip, erspan_id)
    if body.get("preview"):
        return jsonify({"ok": True, "commands": cmds, "dest_ip": dest_ip,
                        "origin_ip": origin_ip})
    # clear any previous session on its own: deleting a session that isn't
    # there prints a notice apply_config counts as an error, which used to
    # trip the failure path below and delete the mirror we just built
    sess.apply_config(capmod.erspan_teardown_commands())
    results, errors = sess.apply_config(
        [c for c in cmds if not c.startswith("no monitor session")])
    if errors:
        sess.apply_config(capmod.erspan_teardown_commands())
        return jsonify({"ok": False, "error": "switch rejected the mirror",
                        "errors": errors, "commands": cmds})
    # prove it actually took — IOS-XE can accept every line and still drop
    # the session, so trust the switch's own view, not the lack of errors
    chk = sess.run(f"show monitor session {capmod.APP_ERSPAN_SESSION} "
                   "| include Status", timeout=30)
    if "Enabled" not in chk:
        return jsonify({"ok": False, "commands": cmds,
                        "error": "the switch accepted the config but the "
                                 "session did not come up: " + chk.strip()[:120]})
    # ERSPAN builds a GRE tunnel, which needs a routing table. A switch in
    # pure L2 mode (ip default-gateway, no ip routing) brings the tunnel up
    # for a few seconds and then drops it — traffic simply stops mid-capture
    # with nothing logged against the session itself.
    l3 = sess.run("show running-config | include ^ip routing", timeout=30)
    warning = None
    if "ip routing" not in l3:
        warning = ("this switch has no 'ip routing' (it uses ip "
                   "default-gateway), so the ERSPAN GRE tunnel will drop "
                   "after a few seconds. Enable ip routing on the switch, "
                   "or capture from one that routes.")

    def teardown():
        try:
            hub.session(dev).apply_config(capmod.erspan_teardown_commands())
        except Exception:
            pass

    try:
        # only GRE from the switch matters; user filters apply to the inner
        # packets at decode time
        meta = _capture.start(iface, flt=f"proto gre and src host {origin_ip}",
                              mode="erspan", seconds=seconds, decode=True,
                              on_stop=teardown)
    except Exception as e:
        teardown()
        return jsonify({"ok": False, "error": str(e)})
    return jsonify({"ok": True, "meta": meta, "commands": cmds,
                    "dest_ip": dest_ip, "origin_ip": origin_ip,
                    "warning": warning})


@app.route("/api/capture/start", methods=["POST"])
def api_capture_start():
    body = request.json or {}
    try:
        meta = _capture.start(
            body.get("iface", ""), flt=body.get("filter", ""),
            mode=body.get("mode", "live"),
            seconds=int(body.get("seconds") or 0),
            count=int(body.get("count") or 0))
        return jsonify({"ok": True, "meta": meta})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/capture/stop", methods=["POST"])
def api_capture_stop():
    return jsonify({"ok": True, "meta": _capture.stop()})


@app.route("/api/capture/packets")
def api_capture_packets():
    return jsonify(_capture.snapshot(int(request.values.get("cursor", 0))))


@app.route("/api/capture/download")
def api_capture_download():
    snap = _capture.snapshot()
    pcap = (snap.get("meta") or {}).get("pcap")
    if not pcap or not os.path.exists(pcap):
        return api_error("no pcap captured yet — run a capture in pcap mode", 404)
    return send_file(pcap, mimetype="application/vnd.tcpdump.pcap",
                     as_attachment=True, download_name="mirror-capture.pcap")


@app.route("/api/unifi/port", methods=["POST"])
def api_unifi_port():
    """Port override on a UniFi device: name, PoE mode, enable/disable."""
    body = request.json or {}
    try:
        c = _unifi_client()
        if c is None:
            return jsonify({"ok": False, "error": "UniFi not configured"})
        st = body.get("set", {})
        c.set_port(body.get("mac"), body.get("port_idx"),
                   name=st.get("name"),
                   poe_mode=st.get("poe_mode"),
                   forward=st.get("forward"),
                   native_id=st.get("native_id"),
                   autoneg=st.get("autoneg"),
                   speed=st.get("speed"),
                   full_duplex=st.get("full_duplex"),
                   isolation=st.get("isolation"),
                   mirror_from=st.get("mirror_from"))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/unifi/cycle", methods=["POST"])
def api_unifi_cycle():
    body = request.json or {}
    try:
        c = _unifi_client()
        if c is None:
            return jsonify({"ok": False, "error": "UniFi not configured"})
        c.power_cycle(body.get("mac"), body.get("port_idx"))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ---------------- network map ----------------
# Discovery is explicit (the Refresh button) and its result is stored in
# data/netmap.json together with the node positions, so opening the map is
# instant and a dragged layout survives restarts and other browsers.

_discovery_lock = threading.Lock()    # one discovery at a time
_netmap_file_lock = threading.Lock()  # read-modify-write of netmap.json

_DEFAULT_RE = re.compile(
    r"^ip route 0\.0\.0\.0 0\.0\.0\.0 (\S+)(?: ([\d.]+))?", re.M)
_GATEWAY_RE = re.compile(r"^ip default-gateway ([\d.]+)", re.M)


def _load_netmap():
    try:
        with open(NETMAP_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_netmap(m):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = NETMAP_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f)
    os.replace(tmp, NETMAP_PATH)


def _netmap_reply(m):
    off = {d["id"] for d in load_settings()["devices"] if d.get("off")}
    for n in (m.get("graph") or {}).get("nodes", []):
        n["deactivated"] = n.get("device_id") in off
    return jsonify({"graph": m.get("graph"),
                    "positions": m.get("positions", {}),
                    "discovered_at": m.get("discovered_at"),
                    "took_sec": m.get("took_sec")})


def _discover_device(cfg):
    """Interrogate one device for the map. Runs in a worker thread; every
    device has its own session, so devices are queried in parallel."""
    entry = {"id": cfg["id"], "name": cfg.get("name"),
             "role": cfg.get("role", "router"), "online": False,
             "interfaces": [], "neighbors": [], "defaults": []}
    try:
        sess = hub.session(cfg["id"])
        if cfg.get("role") == "tc":
            # no CDP and no running-config: it's on the map by its address,
            # and its cable shows up from the switch's side
            sess.ensure_connected()
            host = (cfg.get("telnet") or {}).get("host")
            entry.update(hostname=cfg.get("name"), online=True, interfaces=[
                {"name": "Ethernet", "ip": host, "mask": None, "dhcp": False,
                 "live_ip": host, "oper": "up", "description": None}] if host else [])
            return entry
        brief = {}
        for line in sess.run("show ip interface brief",
                             timeout=90).splitlines():
            parts = line.split()
            if len(parts) >= 6 and parts[0][0].isalpha() \
                    and parts[0] != "Interface":
                brief[parts[0]] = {
                    "live_ip": parts[1] if parts[1] != "unassigned" else None,
                    "oper": parts[-1]}
        entry["hostname"] = sess.hostname
        entry["neighbors"] = netmapmod.parse_cdp_detail(
            sess.run("show cdp neighbors detail", timeout=120))
        entry["neighbors"] += netmapmod.parse_lldp_detail(
            sess.run("show lldp neighbors detail", timeout=120))
        st = refresh_state(cfg["id"])       # masks + dhcp flags live here
        for i in st["parsed"]["interfaces"]:
            ip = i.get("ip") or {}
            b = brief.get(i["name"], {})
            entry["interfaces"].append({
                "name": i["name"],
                "ip": ip.get("address") if ip.get("address") != "dhcp"
                else None,
                "mask": ip.get("mask") or None,
                "dhcp": ip.get("address") == "dhcp",
                "live_ip": b.get("live_ip"),
                "oper": b.get("oper"),
                "description": i.get("description"),
            })
        raw = st["raw_config"]
        for m in _DEFAULT_RE.finditer(raw):
            entry["defaults"].append(m.group(2) or m.group(1))
        entry["defaults"] += _GATEWAY_RE.findall(raw)
        entry["online"] = True
    except Exception as e:
        entry["error"] = str(e)
    return entry


@app.route("/api/netmap")
def api_netmap():
    """The stored map — never triggers discovery."""
    with _netmap_file_lock:
        return _netmap_reply(_load_netmap())


@app.route("/api/netmap/refresh", methods=["POST"])
def api_netmap_refresh():
    """Re-discover every configured device and store the result. A device
    that can't be reached keeps its last-known links, flagged stale, so an
    outage shows as a red box instead of a site vanishing from the map."""
    if not _discovery_lock.acquire(blocking=False):
        return api_error("a discovery is already running", 409)
    try:
        t0 = time.time()
        cfgs = load_settings()["devices"]
        with _netmap_file_lock:
            prev = {d["id"]: d for d in _load_netmap().get("devs", [])}
        with ThreadPoolExecutor(max_workers=min(16, max(1, len(cfgs)))) as ex:
            devs = list(ex.map(_discover_device, cfgs))
        for n, d in enumerate(devs):
            old = prev.get(d["id"])
            if not d["online"] and old and (old.get("interfaces")
                                            or old.get("neighbors")):
                devs[n] = {**old, "online": False, "stale": True,
                           "error": d.get("error")}
        graph = netmapmod.build_map(devs)
        try:
            c = _unifi_client()
            if c:
                netmapmod.merge_unifi(graph,
                                      unifimod.summarize_devices(c.devices()),
                                      c.networks())
        except Exception as e:
            graph["unifi_error"] = str(e)
        with _netmap_file_lock:
            m = _load_netmap()   # re-read: layout saves may have landed
            m.update(graph=graph, devs=devs, discovered_at=time.time(),
                     took_sec=round(time.time() - t0, 1))
            m.setdefault("positions", {})
            _save_netmap(m)
            return _netmap_reply(m)
    finally:
        _discovery_lock.release()


@app.route("/api/netmap/layout", methods=["POST"])
def api_netmap_layout():
    """Store where the devices were dragged to: {key: {x, y}}. Bad entries
    are dropped; an empty object resets the layout."""
    given = (request.json or {}).get("positions")
    if not isinstance(given, dict):
        return api_error("positions must be an object", 400)
    pos = {}
    for k, v in list(given.items())[:5000]:
        try:
            x, y = float(v["x"]), float(v["y"])
        except (TypeError, KeyError, ValueError):
            continue
        if math.isfinite(x) and math.isfinite(y):
            pos[str(k)[:300]] = {"x": round(x, 1), "y": round(y, 1)}
    with _netmap_file_lock:
        m = _load_netmap()
        m["positions"] = pos
        _save_netmap(m)
    return jsonify({"ok": True, "count": len(pos)})


def _shut_note(dev, port, closing, typed, keep=None):
    """The description a port gets for being shut or enabled, or None. keep:
    what the page showed, as its setting may still be on the way."""
    if not switchmod.PORT_RE.match(port):
        return None                      # refused with a reason further on
    conf = load_settings()["port_shut"]
    running = hub.session(dev).run(f"show running-config interface {port}", timeout=60)
    return switchmod.shut_description(running, closing, typed, conf["message"], conf["earlier"],
                                      conf["keep_old"] if keep is None else bool(keep))


@app.route("/api/switch/port", methods=["POST"])
def api_switch_port():
    dev = req_device("switch")
    body = request.json or {}
    changes = body.get("set", {})
    note = None
    if "enabled" in changes:
        note = _shut_note(dev, body.get("port", ""), not changes["enabled"], changes.get("description"),
                          body.get("keep_old"))
        if note is not None:
            changes = {**changes, "description": note}
    cmds = switchmod.generate_port_commands(body.get("port", ""), changes)
    # assigning an access VLAN? make sure every trunk on this switch
    # carries it, or the new VLAN is an island (the classic gotcha)
    trunks_updated = []
    vlan = changes.get("vlan")
    if changes.get("mode") != "trunk" and vlan not in (None, "", "trunk",
                                                       "routed"):
        trunks = switchmod.parse_trunk_allowed(
            hub.session(dev).run("show interfaces trunk", timeout=60))
        add_cmds, trunks_updated = switchmod.generate_trunk_vlan_add(
            trunks, int(vlan), skip_port=body.get("port", ""))
        cmds += add_cmds
    results, errors = hub.session(dev).apply_config(cmds)
    return jsonify({"ok": not errors, "commands": cmds,
                    "trunks_updated": trunks_updated, "described": note,
                    "results": results, "errors": errors})


@app.route("/api/switch/vlan", methods=["POST"])
def api_switch_vlan():
    dev = req_device("switch")
    body = request.json or {}
    cmds = switchmod.generate_vlan_commands(body.get("id"),
                                            body.get("name"),
                                            delete=body.get("delete", False))
    if body.get("delete") and not body.get("force"):
        ask = confdiffmod.cutoff(refresh_state(dev)["raw_config"], cmds, _address_of(dev))
        if ask:
            return jsonify({"ok": False, "commands": cmds, "results": [], "errors": [], "ask": ask})
    results, errors = hub.session(dev).apply_config(cmds)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


# ---------------- dial peers (router) ----------------

@app.route("/api/dialpeers")
def api_dialpeers():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    return jsonify({"dial_peers": parsed["dial_peers"],
                    "voice_ports": [v["name"] for v in parsed["voice_ports"]]})


@app.route("/api/dialpeers/trace", methods=["POST"])
def api_dialpeers_trace():
    """Trace where one number, or a sampled range, would route on this device."""
    dev = req_device("router")
    body = request.json or {}
    sess = hub.session(dev)
    numbers = []
    if body.get("range_start") and body.get("range_end"):
        numbers = pathmod.sample_range(body["range_start"], body["range_end"])
    elif body.get("number"):
        numbers = [str(body["number"]).strip()]
    if not numbers:
        return api_error("give a number or a range", 400)
    results = []
    for num in numbers:
        if not re.match(r"^[\d*#]{1,20}$", num):
            continue
        parsed = pathmod.parse_dialplan(
            sess.run(f"show dialplan number {num}", timeout=30))
        if parsed["no_match"]:
            # variable-length (T) patterns only appear with the timeout keyword
            parsed = pathmod.parse_dialplan(
                sess.run(f"show dialplan number {num} timeout", timeout=30))
        winner = next((p for p in parsed["peers"]
                       if p["tag"] == parsed["winner_tag"]), None)
        results.append({
            "number": num,
            "no_match": parsed["no_match"],
            "winner_tag": parsed["winner_tag"],
            "hop": pathmod.describe_hop(winner) if winner else None,
            "peers": [{**p, "hop": pathmod.describe_hop(p),
                       "is_winner": p["tag"] == parsed["winner_tag"]}
                      for p in parsed["peers"]],
        })
    return jsonify({"results": results})


@app.route("/api/dialpeers/preview", methods=["POST"])
def api_dialpeers_preview():
    body = request.json or {}
    cmds = generate_dial_peer_commands(body.get("peer", {}),
                                       delete=body.get("delete", False))
    return jsonify({"commands": cmds})


@app.route("/api/dialpeers/apply", methods=["POST"])
def api_dialpeers_apply():
    dev = req_device("router")
    body = request.json or {}
    cmds = generate_dial_peer_commands(body.get("peer", {}),
                                       delete=body.get("delete", False))
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


# ---------------- call audit ----------------

AUDIT_PATH = os.path.join(DATA_DIR, "callaudit.json")
_audit_lock = threading.Lock()
_audit_cache = {}        # device id -> {raw, live, t, how, error}


def _audit_read(cfg):
    """One router's config and line state. A router that doesn't answer is
    audited from its last backup, and the report says so."""
    dev = cfg["id"]
    try:
        hub.session(dev).retry_now()
        raw = refresh_state(dev)["raw_config"]
        if not backupmod.looks_complete(raw):
            raise RouterError("the configuration came through incomplete")
        sess = hub.session(dev)
        live = {}
        for key, cmd, parse in (
                ("isdn", "show isdn status", auditmod.parse_isdn_status),
                ("ports", "show voice port summary", auditmod.parse_port_types),
                ("sip", "show sip-ua status registrar", auditmod.parse_sip_registrar),
                ("ints", "show interfaces description", circuitsmod.parse_int_desc)):
            live[key] = parse(sess.run(cmd, timeout=60).replace("\r", ""))
        got = {"raw": raw, "live": live, "t": time.time(), "how": "live", "error": None}
    except Exception as e:
        got = {"raw": None, "live": {}, "t": None, "how": "none", "error": str(e)}
        vers = _backups.versions(dev)
        if vers:
            got.update(raw=_backups.read(dev, vers[-1]["id"]), t=vers[-1]["t"], how="backup")
    _audit_cache[dev] = got


def _audit_places(s=None):
    """{place: name} of everything a circuit can end on."""
    s = s or load_settings()
    out = {f"dev:{d['id']}": d.get("name") or d["id"] for d in s["devices"]}
    out.update({f"sys:{x['id']}": x["name"] for x in s["call_audit"].get("systems") or []})
    return out


def _audit_net(refresh=False, read=True):
    """-> (Network, {device id: how it was read}, circuits). read=False: only
    what is already in memory."""
    s = load_settings()
    cfgs = [d for d in s["devices"] if d.get("role") == "router"]
    todo = [d for d in cfgs if refresh or d["id"] not in _audit_cache] if read else []
    if todo:
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
            list(ex.map(_audit_read, todo))
    nodes, status = [], []
    for d in cfgs:
        c = _audit_cache.get(d["id"])
        if not c:
            continue
        if c["raw"]:
            nodes.append(auditmod.Node(d["id"], d.get("name") or d["id"], c["raw"], c["live"]))
        status.append({"id": d["id"], "name": d.get("name") or d["id"], "how": c["how"],
                       "t": c["t"], "error": c["error"]})
    conf = s["call_audit"]
    systems = []
    for x in conf.get("systems") or []:
        nums = auditmod.parse_numbers(x.get("numbers"))
        if x.get("directory"):
            nums += [e["number"] for e in _load_directory() if e["number"].isdigit()]
        systems.append({"id": x["id"], "name": x["name"], "host": x.get("host") or "",
                        "numbers": list(dict.fromkeys(nums))})
    circuits = list(conf.get("circuits") or [])
    codes = circuitsmod.all_codes(_audit_places(s), conf.get("codes"))
    circuits += circuitsmod.found(nodes, codes, [f"sys:{x['id']}" for x in systems],
                                  {c["num"] for c in circuits} | set(conf.get("retired") or []))
    net = auditmod.Network(nodes, circuitsmod.trunks(circuits, nodes), systems,
                           circuitsmod.names(circuits))
    return net, status, circuits


def _place_of(net):
    """session target -> place, for matching dial peers to circuits"""
    def f(node, target):
        w = net.resolve(node, target)
        return ({"node": "dev:", "sys": "sys:"}.get(w[0], "") + w[1]) if w and len(w) > 1 else None
    return f


def _circuit_view(net=None, circuits=None):
    """The circuit list with IDs, state and labels, plus what the page needs
    to edit it. Never talks to a router."""
    s = load_settings()
    if net is None:
        net, _, circuits = _audit_net(read=False)
    places = _audit_places(s)
    chosen = s["call_audit"].get("codes") or {}
    codes = circuitsmod.all_codes(places, chosen)
    ports = {f"dev:{n.id}": {"T1": [c["id"] for c in n.parsed["controllers"]],
                             "ETH": [i["name"] for i in n.parsed["interfaces"]
                                     if re.match(r"(?i)(gig|fast|ten|eth)", i["name"])]}
             for n in net.nodes.values()}
    used = {(c[e]["place"], c[e]["port"]) for c in circuits for e in "az"}
    def up(n, port):
        vp = next(iter(circuitsmod.voice_ports(n, port)), None)
        return bool(vp and vp in (n.live.get("isdn") or {}) and not n.trunk_down(vp))
    loose = [{"place": f"dev:{n.id}", "name": n.name, "port": c["id"], "up": up(n, c["id"]),
              "rides": [f"{x['type']} {x['slots']}" for x in circuitsmod.services(n, c["id"])]}
             for n in net.nodes.values() for c in n.parsed["controllers"]
             if (f"dev:{n.id}", c["id"]) not in used and circuitsmod.services(n, c["id"])]
    return {"loose": loose,
            "rows": circuitsmod.rows(circuits, list(net.nodes.values()), places, codes, _place_of(net),
                                     {c["num"] for c in s["call_audit"].get("circuits") or []}),
            "places": [{"place": p, "name": n, "code": codes[p], "chosen": bool(chosen.get(p)),
                        "ports": ports.get(p)} for p, n in places.items()]}


def _audit_saved():
    try:
        with open(AUDIT_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


@app.route("/api/callaudit")
def api_callaudit():
    s = load_settings()
    return jsonify({"config": s["call_audit"], "last": _audit_saved(), "circuits": _circuit_view(),
                    "directory": len(_load_directory()),
                    "routers": [{"id": d["id"], "name": d.get("name") or d["id"]}
                                for d in s["devices"] if d.get("role") == "router"]})


@app.route("/api/callaudit/config", methods=["POST"])
def api_callaudit_config():
    body = request.json or {}
    systems, ids = [], set()
    for x in body.get("systems") or []:
        name = str(x.get("name") or "").strip()[:60]
        if not name:
            raise ValidationError("give every outside system a name")
        host = str(x.get("host") or "").strip()
        if not re.fullmatch(r"[\w.-]*", host):
            raise ValidationError(f"{name}: the address should look like 10.1.2.1")
        auditmod.parse_numbers(x.get("numbers"))
        sid = re.sub(r"[^a-z0-9-]+", "-", str(x.get("id") or name).lower()).strip("-") or "system"
        while sid in ids:
            sid += "-2"
        ids.add(sid)
        systems.append({"id": sid, "name": name, "host": host,
                        "numbers": str(x.get("numbers") or "").strip(),
                        "directory": bool(x.get("directory"))})
    s = load_settings()
    old = s["call_audit"]
    s["call_audit"] = {**old, "systems": systems}
    places = _audit_places(s)
    codes, seen = {}, {}
    for p, code in (body.get("codes") or {}).items():
        code = str(code or "").strip().upper()
        if p not in places or not code:
            continue
        if not circuitsmod.CODE_RE.fullmatch(code):
            raise ValidationError(f"{code}: a code is up to 12 letters, digits or dashes")
        if code in seen:
            raise ValidationError(f"{places[p]} and {places[seen[code]]} have the same code, {code}")
        seen[code], codes[p] = p, code
    retired = set(old.get("retired") or [])
    circuits = circuitsmod.clean(body.get("circuits") or [], places, retired)
    nums = {c["num"] for c in circuits}
    retired = (retired | {c["num"] for c in old.get("circuits") or []}) - nums
    s["call_audit"] = {"circuits": circuits, "codes": codes, "systems": systems,
                       "retired": sorted(retired)}
    save_settings(s)
    return jsonify({"ok": True, "config": s["call_audit"], "circuits": _circuit_view()})


LISTEN_SEC = 62          # two keepalives, 30 s apart at most


@app.route("/api/circuits/find", methods=["POST"])
def api_circuits_find():
    """Work out which T1 is plugged into which (router/cabling.py), about a
    minute of show commands. -> what the circuit list should say; it isn't
    changed here."""
    if not _audit_lock.acquire(blocking=False):
        return api_error("an audit is already running", 409)
    try:
        net, read, circuits = _audit_net()
        ports = {}
        for n in net.nodes.values():
            if _audit_cache[n.id]["how"] != "live":
                continue
            isdn = auditmod.parse_isdn_status(
                hub.session(n.id).run("show isdn status", timeout=60).replace("\r", ""))
            for p, st in isdn.items():
                if st["up"]:
                    i = next((i for i in n.parsed["interfaces"] if i["name"] == "Serial" + p), None)
                    ports.setdefault(n.id, []).append(cablingmod.Port(
                        (n.id, p), bool(i and i["isdn_protocol_emulate"] == "network")))
        end, missed = time.time() + LISTEN_SEC, []

        def listen(dev):
            try:
                while time.time() < end:
                    for p in ports[dev]:
                        t = time.time()
                        text = hub.session(dev).run(cablingmod.command(p.key[1]), timeout=20)
                        p.heard(t, time.time(), text)
                    if all(len(p.beats) > 2 for d in ports.values() for p in d):
                        return
                    time.sleep(0.3)
            except Exception as e:
                missed.append(f"{net.nodes[dev].name}: {e}")
        if ports:
            with ThreadPoolExecutor(max_workers=len(ports)) as ex:
                list(ex.map(listen, ports))
        got = cablingmod.match([p for d in ports.values() for p in d])
    finally:
        _audit_lock.release()

    def end_of(key):
        return {"place": f"dev:{key[0]}", "port": key[1].split(":")[0]}

    def says(key):
        """what its dial peers call it, for a port nobody answered"""
        return next((q["desc"] for q in net.nodes[key[0]].peers if key[1] in q["ports"] and q["desc"]), "")
    listed = {(c[e]["place"], c[e]["port"]): (c, f) for c in circuits if c["type"] == "T1"
              for e, f in ("az", "za")}
    found = []
    for a, z in got["pairs"]:
        a, z = end_of(a), end_of(z)
        was = [listed[k] for k in ((a["place"], a["port"]), (z["place"], z["port"])) if k in listed]
        same = len(was) == 2 and was[0][0]["num"] == was[1][0]["num"]
        found.append({"a": a, "z": z, "status": "same" if same else "moved" if was else "new",
                      "replaces": sorted({c["num"] for c, _ in was}) if not same else []})
    return jsonify({"found": found, "missed": missed,
                    "unsure": [[end_of(k) for k in g] for g in got["unsure"]],
                    "alone": [{**end_of(k), "says": says(k)} for k in got["alone"]],
                    "unread": [r["name"] for r in read if r["how"] != "live"]})


@app.route("/api/circuits/labels", methods=["POST"])
def api_circuits_labels():
    """Descriptions that carry the circuit IDs and say where each T1 goes.
    {preview} lists the commands per router; without it, {router} gets them
    (running-config only). {peers}: the dial peers of the T1s too."""
    body = request.json or {}
    peers = bool(body.get("peers"))
    preview, dev = bool(body.get("preview")), body.get("router")
    if not preview:
        cfg = hub.device_conf(dev)
        _audit_read(cfg)                 # never write from an old reading
        if _audit_cache[dev]["how"] != "live":
            raise RouterError(f"{cfg.get('name') or dev} didn't answer: {_audit_cache[dev]['error']}")
    net, _, circuits = _audit_net(read=preview)
    places = _audit_places()
    codes = circuitsmod.all_codes(places, load_settings()["call_audit"].get("codes"))
    out = []
    for n in net.nodes.values():
        items = [l for c in circuits for e in "az" if c[e]["place"] == f"dev:{n.id}"
                 for l in circuitsmod.labels(n, c, e, codes, _place_of(net), places)]
        items += circuitsmod.spares(n, {c[e]["port"] for c in circuits for e in "az"
                                        if c["type"] == "T1" and c[e]["place"] == f"dev:{n.id}"})
        out.append({"device": n.id, "name": n.name, "live": _audit_cache[n.id]["how"] == "live",
                    "commands": circuitsmod.label_commands(items, peers), "labels": len(items)})
    if preview:
        return jsonify({"routers": out})
    cmds = next(r["commands"] for r in out if r["device"] == dev)
    results, errors = hub.session(dev).apply_config(cmds) if cmds else ([], [])
    _audit_read(hub.device_conf(dev))
    return jsonify({"ok": not errors, "commands": cmds, "results": results, "errors": errors,
                    "circuits": _circuit_view()})


@app.route("/api/callaudit/run", methods=["POST"])
def api_callaudit_run():
    """Follow every call on paper. {refresh, number?, device?}: with a number,
    only calls to and from it; with a device too, as if the number had just
    been added there. Never changes a router."""
    body = request.json or {}
    number = str(body.get("number") or "").strip()
    if number and not re.fullmatch(r"\d{1,15}", number):
        return api_error("the number should be digits only", 400)
    if not _audit_lock.acquire(blocking=False):
        return api_error("an audit is already running", 409)
    try:
        net, read, _ = _audit_net(bool(body.get("refresh")))
        if not net.nodes:
            return api_error("no router could be read: " + "; ".join(
                f"{r['name']}: {r['error']}" for r in read), 502)
        added = None
        if number:
            owners = net.owners.get(number, [])
            dev = body.get("add_to")
            if dev and ("node", dev) not in owners:
                if dev not in net.nodes:
                    return api_error("that router couldn't be read", 400)
                if owners:
                    return api_error(f"{number} is already on {net.place_name(owners[0])}", 400)
                node, cmds, jack = auditmod.add_number(net.nodes[dev], number)
                net = auditmod._rebuild(net, {dev: node.raw})
                added = {"device": dev, "name": node.name, "commands": cmds, "jack": jack}
            elif not dev and not owners:
                return api_error(f"{number} isn't on any router yet — pick the router "
                                 "you want to add it to", 400)
        rep = auditmod.report(net, number or None)
        view = _circuit_view()
        # kept with the result: it explains the failures even after a restart
        rep.update(routers=read, t=time.time(), number=number or None, added=added,
                   unlisted=[{k: l[k] for k in ("place", "name", "port")} for l in view["loose"] if l["up"]])
        if not number:
            tmp = AUDIT_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(rep, f)
            os.replace(tmp, AUDIT_PATH)
        return jsonify({**rep, "circuits": view})
    finally:
        _audit_lock.release()


@app.route("/api/callaudit/apply", methods=["POST"])
def api_callaudit_apply():
    """Send one router the commands the last audit suggested for it
    (running-config only). Its config is backed up first, and if it changed
    since the audit nothing is sent."""
    dev, t = (request.json or {}).get("router"), (request.json or {}).get("t")
    last = _audit_saved() or {}
    fix = next((f for f in (last.get("fix") or {}).get("commands", []) if f["device"] == dev), None)
    if not fix or last.get("t") != t:
        return api_error("that suggestion is from an older audit; check again first", 409)
    if not _audit_lock.acquire(blocking=False):
        return api_error("an audit is already running", 409)
    try:
        cfg = hub.device_conf(dev)
        was = _audit_cache.get(dev)
        _audit_read(cfg)
        now = _audit_cache[dev]
        if now["how"] != "live":
            raise RouterError(f"{fix['name']} didn't answer: {now['error']}")
        if not was or was["how"] != "live":
            return api_error("read the routers and check again first", 409)
        if backupmod.normalize(was["raw"]) != backupmod.normalize(now["raw"]):
            return api_error(f"{fix['name']} has changed since the audit; check again first", 409)
        _backups.save(dev, now["raw"], keep=int(load_settings()["backups"]["keep"]))
        results, errors = hub.session(dev).apply_config(fix["commands"])
        _audit_read(cfg)
        print(f"[audit] {(g.user or {}).get('name', 'somebody')} sent {len(fix['commands'])} lines to "
              f"{fix['name']}" + (f", {len(errors)} refused" if errors else ""), flush=True)
        return jsonify({"ok": not errors, "errors": errors, "results": results})
    finally:
        _audit_lock.release()


@app.route("/api/callaudit/trace", methods=["POST"])
def api_callaudit_trace():
    """One call, step by step. {from: number or "sys:<id>", to: number}"""
    body = request.json or {}
    frm, to = str(body.get("from") or "").strip(), str(body.get("to") or "").strip()
    if not re.fullmatch(r"\d{1,20}", to):
        return api_error("the number to dial should be digits only", 400)
    net, _, _ = _audit_net()
    if frm.startswith("sys:"):
        entries = net.entries(frm[4:]) if frm[4:] in net.systems else []
        if not entries:
            return api_error("no T1 or network peer leads to that system", 400)
        calls = [lambda live, e=e: net.call_from_system(frm[4:], e, to, live) for e in entries]
    else:
        hit = [(n.id, s) for n in net.nodes.values() for s in n.sources if s["number"] == frm]
        if not hit:
            return api_error(f"{frm or 'that number'} isn't a phone on any router the "
                             "audit has read", 400)
        calls = [lambda live: net.call(hit[0][0], hit[0][1], to, live)]
    out = []
    for run in calls:
        now = net.judge(to, run(True))
        up = net.judge(to, run(False)) if now["code"] != "ok" else now
        if now["code"] == "down" and up["code"] != "ok":
            now = up
        out.append({"status": "ok" if now["code"] == "ok" else "down" if up["code"] == "ok" else "fail",
                    "reason": now["reason"], "hops": now["hops"]})
    return jsonify({"from": frm, "to": to, "paths": out})


# ---------------- dial plan ----------------

@app.route("/api/dialplan", methods=["GET", "POST"])
def api_dialplan():
    dev = req_device("router")
    if request.method == "GET":
        s = load_settings()
        parsed = parsed_or_refresh(dev)
        trunk_ports = [v["name"] for v in parsed["voice_ports"] if ":" in v["name"]]
        managed = [p for p in parsed["dial_peers"] if 899 <= p["tag"] <= 999]
        return jsonify({"plan": s.get("dial_plan", {
                            "trunk_port": trunk_ports[0] if trunk_ports else "",
                            "access_digit": "9",
                            "unknown_to_trunk": True,
                            "exclusions": []}),
                        "trunk_ports": trunk_ports,
                        "managed_peers": [{"tag": p["tag"],
                                           "pattern": p["destination_pattern"],
                                           "description": p["description"]}
                                          for p in managed]})
    body = request.json or {}
    plan = body.get("plan", {})
    # the SIP trunk has its own panel; its stored config always rides along
    plan["sip_trunk"] = load_settings().get("sip_trunk", {})
    parsed = parsed_or_refresh(dev)
    cmds, warnings = dialplanmod.generate_dial_plan(parsed, plan)
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings})
    results, errors = hub.session(dev).apply_config(cmds)
    s = load_settings()
    s["dial_plan"] = {k: v for k, v in plan.items() if k != "sip_trunk"}
    save_settings(s)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


@app.route("/api/siptrunk", methods=["GET", "POST"])
def api_siptrunk():
    dev = req_device("router")
    s = load_settings()
    if request.method == "GET":
        parsed = parsed_or_refresh(dev)
        ifaces = [i["name"] for i in parsed["interfaces"]
                  if not i["name"].startswith(("Async", "Group-Async", "NVI"))]
        cfg = dict(s.get("sip_trunk", {}))
        cfg.pop("password", None)
        cfg["password_set"] = bool(s.get("sip_trunk", {}).get("password"))
        return jsonify({"trunk": cfg, "interfaces": ifaces})
    body = request.json or {}
    cfg = body.get("trunk", {})
    if not cfg.get("password") and s.get("sip_trunk", {}).get("password"):
        cfg["password"] = s["sip_trunk"]["password"]   # keep stored secret
    parsed = parsed_or_refresh(dev)
    # resolve the live DHCP gateway on the egress interface — static routes
    # need a real next hop (IOS rejects 'dhcp' after an interface name)
    if cfg.get("enabled") and (cfg.get("egress") or "").strip():
        cur = gw = None
        for line in hub.session(dev).run("show dhcp lease",
                                         timeout=30).splitlines():
            mi = re.search(r"Interface:\s*(\S+)", line)
            if mi:
                cur = mi.group(1)
            mg = re.search(r"default-gateway addr:\s*([\d.]+)", line)
            if mg and cur == cfg["egress"].strip():
                gw = mg.group(1)
        if gw:
            cfg["gateway"] = gw
    # resolve the SIP target's own address(es) — signaling often lives
    # outside the provider's published media ranges, and the REGISTER has
    # to leave via the internet interface too
    resolve_warn = []
    tgt = cfg.get("target") or ""
    host = tgt.split(":", 1)[1] if ":" in tgt else ""
    if cfg.get("enabled") and host:
        if re.match(r"^[\d.]+$", host):
            cfg["signaling_ips"] = [host]
        else:
            try:
                cfg["signaling_ips"] = sorted(
                    {ai[4][0] for ai in
                     socket.getaddrinfo(host, 5060, socket.AF_INET)})
            except OSError:
                resolve_warn.append(
                    f"couldn't resolve {host} from the app server — no "
                    "signaling route added; SIP may leave via the default "
                    "route instead of the internet interface")
    # 1) provider plumbing: routes + credentials
    cmds, warnings = dialplanmod.generate_sip_trunk_support(parsed, cfg)
    warnings += resolve_warn
    cfg.pop("gateway", None)        # discovered, not user config
    cfg.pop("signaling_ips", None)  # don't persist either
    # 2) dial-peer integration: regenerate the dial plan with trunk state
    plan = dict(s.get("dial_plan", {}))
    plan["sip_trunk"] = cfg
    dp_cmds, dp_warn = dialplanmod.generate_dial_plan(parsed, plan)
    all_cmds = cmds + dp_cmds
    if body.get("preview"):
        return jsonify({"commands": all_cmds, "warnings": warnings + dp_warn})
    results, errors = hub.session(dev).apply_config(all_cmds)
    s["sip_trunk"] = cfg
    save_settings(s)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": all_cmds,
                    "warnings": warnings + dp_warn,
                    "results": results, "errors": errors})


@app.route("/api/ringgroup", methods=["GET", "POST"])
def api_ringgroup():
    """Inbound-outside-call ring group: which extensions blast-ring when
    a call arrives on the SIP trunk's number."""
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    members = dialplanmod.parse_ring_group(parsed.get("raw", ""))
    if request.method == "GET":
        return jsonify({"members": members})
    body = request.json or {}
    if "members" in body:
        members = [str(x) for x in body["members"]]
    else:
        num = re.sub(r"\D", "", str(body.get("number", "")))
        if not num:
            return jsonify({"error": "no number given"}), 400
        members = [m for m in members if m != num]
        if body.get("member"):
            members.append(num)
    did = load_settings().get("sip_trunk", {}).get("caller_id", "")
    cmds, warnings = dialplanmod.generate_ring_group(parsed, members, did)
    if body.get("preview"):
        return jsonify({"commands": cmds, "warnings": warnings,
                        "members": members})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "members": members,
                    "commands": cmds, "warnings": warnings,
                    "results": results, "errors": errors})


# ---------------- voice ports (router) ----------------

@app.route("/api/voiceports")
def api_voiceports():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    peers_by_port = {}
    for p in parsed["dial_peers"]:
        if p.get("port"):
            peers_by_port.setdefault(p["port"], []).append(
                {"tag": p["tag"], "pattern": p["destination_pattern"]})
    ports = []
    for v in parsed["voice_ports"]:
        v = dict(v)
        v["dial_peers"] = peers_by_port.get(v["name"], [])
        ports.append(v)
    return jsonify({"voice_ports": ports})


# ---------------- IP phones (router + switch discovery) ----------------

def _cme_server_ip(parsed):
    g = parsed.get("voice_register_global") or {}
    if g.get("source_address"):
        return g["source_address"]
    for i in parsed.get("interfaces", []):
        if i["name"] == "GigabitEthernet0/1" and i.get("ip") \
                and i["ip"]["address"] != "dhcp":
            return i["ip"]["address"]
    return "172.24.9.1"


@app.route("/api/phones")
def api_phones():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    models = load_settings().get("phones", {}).get("models", {})
    dn_by_id = {d["id"]: d for d in parsed["voice_register_dns"]}
    phones = []
    for p in parsed["voice_register_pools"]:
        dn = dn_by_id.get(p.get("dns", {}).get(1))
        mac = p.get("mac") if p.get("mac") and not p["mac"].startswith("ip:") else None
        phones.append({
            "protocol": "sip",
            "pool_id": p["id"], "mac": p.get("mac"),
            "number": dn.get("number") if dn else None,
            "label": p.get("description") or (dn.get("name") if dn else None),
            "vendor": phonesmod.vendor_for_mac(mac) if mac else "?",
            "model": models.get(phonesmod.mac_flat(mac), "auto") if mac else "",
        })
    edn_by_id = {d["id"]: d for d in parsed["ephone_dns"]}
    for e in parsed["ephones"]:
        m = re.search(r"1:(\d+)", e.get("buttons") or "")
        dn = edn_by_id.get(int(m.group(1))) if m else None
        phones.append({
            "protocol": "sccp",
            "pool_id": e["id"], "mac": e.get("mac"),
            "number": dn.get("number") if dn else None,
            "label": dn.get("name") if dn else None,
            "vendor": "cisco-sccp",
            # CME writes these phones' config itself, so the ephone's own
            # `type` is the useful identity, not one of our model keys
            "model": "cisco79xx-sccp",
            "phone_type": e.get("type") or "",
        })
    return jsonify({
        "global": parsed["voice_register_global"],
        "telephony_service": parsed["telephony_service"] is not None,
        "phones": phones,
        "server_ip": _cme_server_ip(parsed),
        "tftp_files": parsed["tftp_server_files"],
        "phone_models": phonesmod.PHONE_MODELS,
        "sccp_types": phonesmod.SCCP_TYPES,
        "option_150": bool(load_settings().get("phones", {}).get("option_150")),
    })


@app.route("/api/phones/sipaccount", methods=["POST"])
def api_phones_sipaccount():
    """Create a SIP account for a softphone/ATA on any routed subnet and
    hand back the credentials to give the user."""
    import secrets, string
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    body = request.json or {}
    if not (body.get("password") or "").strip():
        alphabet = string.ascii_letters + string.digits
        body["password"] = "".join(secrets.choice(alphabet) for _ in range(12))
    cmds = phonesmod.generate_remote_sip_account(parsed, body)
    if body.get("preview"):
        return jsonify({"commands": cmds})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    g = parsed.get("voice_register_global") or {}
    return jsonify({
        "ok": not errors, "commands": cmds,
        "results": results, "errors": errors,
        "credentials": {
            "server": g.get("source_address") or _cme_server_ip(parsed),
            "port": g.get("port") or 5060,
            "number": str(body.get("number", "")).strip(),
            "username": (body.get("username") or str(body.get("number", ""))).strip(),
            "password": body["password"],
        }})


@app.route("/api/phones/setup", methods=["POST"])
def api_phones_setup():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    body = request.json or {}
    src = body.get("source_ip") or _cme_server_ip(parsed)
    s = load_settings()
    opt150 = bool(body.get("option_150", s.get("phones", {}).get("option_150")))
    cmds = phonesmod.generate_cme_setup(
        src,
        max_pool=int(body.get("max_pool", 42)),
        max_dn=int(body.get("max_dn", 100)),
        option_150=opt150)
    # telephony-service (SCCP) is opt-in: merely having it enabled makes
    # SPA5xx phones auto-detect "CME" and flip into SPCP mode, which
    # CME 7.1 cannot register (StationSPCPRegisterTokenReject).
    if body.get("enable_sccp"):
        cmds += phonesmod.generate_sccp_setup(src)
    results, errors = hub.session(dev).apply_config(cmds)
    s["phones"]["option_150"] = opt150
    save_settings(s)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


@app.route("/api/phones/apply", methods=["POST"])
def api_phones_apply():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    body = request.json or {}
    phone = body.get("phone", {})
    delete = body.get("delete", False)
    if phone.get("protocol") == "sccp":
        cmds = phonesmod.generate_sccp_phone(parsed, phone, delete=delete)
    else:
        cmds = phonesmod.generate_sip_phone(parsed, phone, delete=delete)
    results, errors = hub.session(dev).apply_config(cmds, timeout=60)
    # remember which phone family this MAC is, so only its own bootstrap
    # files get generated — nothing on the router can hold this (CME 7.1
    # has no 'type 8841'), so it lives in our settings keyed by MAC
    if phone.get("mac"):
        flat = phonesmod.mac_flat(phone["mac"])
        model = (phone.get("model") or "").strip()
        if flat and (delete or model in phonesmod.PHONE_MODELS):
            s = load_settings()
            s["phones"].setdefault("models", {})
            if delete:
                s["phones"]["models"].pop(flat, None)
            else:
                s["phones"]["models"][flat] = model
            save_settings(s)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


@app.route("/api/phones/discover")
def api_phones_discover():
    sw = request.values.get("device")
    if not sw or hub.device_conf(sw).get("role") != "switch":
        sw = hub.default_id("switch")
    sess = hub.session(sw)
    cdp = sess.run("show cdp neighbors detail", timeout=60)
    poe = switchmod.parse_power_inline(sess.run("show power inline", timeout=60))
    found = phonesmod.parse_cdp_phones(cdp)
    for f in found:
        short = f["switch_port"].replace("GigabitEthernet", "Gi") \
                                .replace("TenGigabitEthernet", "Te")
        p = poe.get(short) or poe.get(f["switch_port"]) or {}
        f["poe_device"] = p.get("poe_device")
        f["poe_power"] = p.get("poe_power")
    # mark which are already provisioned
    rparsed = parsed_or_refresh(hub.default_id("router"))
    provisioned = {phonesmod.mac_flat(p["mac"])
                   for p in rparsed["voice_register_pools"]
                   if p.get("mac") and not p["mac"].startswith("ip:")}
    for f in found:
        f["provisioned"] = bool(f["mac"]) and \
            phonesmod.mac_flat(f["mac"]) in provisioned
    return jsonify({"phones": found})


def _lan_ip():
    """This machine's primary LAN IP (the address phones/routers can reach),
    never loopback — used when the requester-seen host is localhost."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))     # no packets sent; just picks the egress iface
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return socket.gethostbyname(socket.gethostname())


def _app_url():
    """This app's address as reachable by phones: the app_host setting, else
    the requester-seen host, but ALWAYS with our listen port (IOS's http
    client omits it from Host:). Falls back to the LAN IP when accessed via
    localhost so the URL baked into phone profiles is never 127.0.0.1."""
    host = load_settings().get("app_host") or request.host.split(":")[0]
    if host in ("127.0.0.1", "localhost", "::1", ""):
        host = _lan_ip()
    return f"{host}:{load_settings()['listen']['port']}"


def _prov_files(parsed, app_url=None):
    """Bootstrap files for every provisioned phone. app_url is left out
    when only the file NAMES matter (the push loop) — it changes content,
    never names, so both callers always agree on the file list."""
    s = load_settings()
    ph = s.get("phones", {})
    return phonesmod.provisioning_files(
        parsed, _cme_server_ip(parsed),
        ph.get("gmt_offset_sec", -18000),
        _load_directory(),
        app_url=app_url,
        models=ph.get("models") or {},
        access_digit=(s.get("dial_plan") or {}).get("access_digit"),
        sip_transport=ph.get("sip_transport", "udp"),
        firmware_load=ph.get("firmware_load", ""),
        idle_seconds=_idle_seconds(s),
        idle_text=(ph.get("idle_text") or "").strip() or None,
        top_text=(ph.get("top_text") or "").strip() or None,
        vvx_bg=(ph.get("vvx_background") or "").strip() or None,
        vvx_ss_min=int(ph.get("vvx_screensaver_min") or 0))


# ---------------- XML phone services (router/xmlapps.py) ----------------

def _idle_seconds(settings=None):
    """Idle screen only counts as configured when it has both a timeout and
    something to say."""
    ph = (settings or load_settings()).get("phones", {})
    try:
        secs = int(ph.get("idle_seconds") or 0)
    except (TypeError, ValueError):
        secs = 0
    return secs if secs > 0 and (ph.get("idle_text") or "").strip() else 0


def _xml(body):
    return Response(body, mimetype="text/xml")


def xml_app(fn):
    """Phone screens must never 500: a phone renders a non-object response
    as a bare "XML Error", which tells whoever is holding it nothing. Any
    failure (dead session, router timeout) comes back as a readable screen
    instead — and stays a 200, or the phone won't render it."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return _xml(fn(*a, **kw))
        except Exception as e:            # noqa: BLE001 — last line of defence
            app.logger.warning("xml app %s failed: %s", request.path, e)
            return _xml(xmlmod.error(f"{type(e).__name__}: {e}"))
    return wrapper


def _xml_base():
    return f"http://{_app_url()}/api/xml"


# what the Services menu offers, in order
XML_APPS = [("Show Directory", "dir.xml"),
            ("Find a Name", "search.xml"),
            ("Extensions", "extensions.xml"),
            ("Recent Calls", "calls.xml")]


@app.route("/api/xml/menu.xml")
@xml_app
def api_xml_menu():
    return xmlmod.main_menu(_xml_base(), XML_APPS)


@app.route("/api/xml/dir.xml")
@xml_app
def api_xml_dir():
    return xmlmod.directory_menu(_load_directory(), _xml_base())


@app.route("/api/xml/dir-<int:page>.xml")
@xml_app
def api_xml_dir_page(page):
    return xmlmod.directory_page(_load_directory(), max(0, page))


@app.route("/api/xml/search.xml")
@xml_app
def api_xml_search():
    q = request.values.get("q")
    if q is None:
        return xmlmod.search_form(f"{_xml_base()}/search.xml")
    return xmlmod.search_results(_load_directory(), q)


@app.route("/api/xml/extensions.xml")
@xml_app
def api_xml_extensions():
    """Live extension states. Cheaper than the dashboard's poll on purpose:
    the roster comes from the cached parsed config, and only the two (three
    with SCCP phones) show commands that decide registered / on-a-call are
    run — a phone poking at this shouldn't tie up the console for a
    dashboard-sized sweep. Analog hook detail is skipped for the same
    reason; a busy analog port still shows up via the active-call table."""
    dev = hub.default_id("router")
    parsed = parsed_or_refresh(dev)
    sess = hub.session(dev)
    regs = phonesmod.parse_sip_registrar(
        sess.run("show sip-ua status registrar", timeout=30))
    calls = phonesmod.parse_active_calls_brief(
        sess.run("show call active voice brief", timeout=30))
    eph = None
    if parsed.get("ephones"):
        eph = phonesmod.parse_ephone_status(sess.run("show ephone", timeout=45))
    grid = phonesmod.build_extension_grid(parsed, {}, calls, regs, eph)
    return xmlmod.extensions_screen(grid)


@app.route("/api/xml/calls.xml")
@xml_app
def api_xml_calls():
    s = load_settings()
    return xmlmod.recent_calls_screen(
        store.calls(rate_per_minute=s["billing"]["rate_per_minute"],
                    minimum_sec=s["billing"]["minimum_sec"]))


@app.route("/api/xml/idle.xml")
@xml_app
def api_xml_idle():
    ph = load_settings().get("phones", {})
    return xmlmod.idle_screen((ph.get("idle_text") or "").strip()
                              or "Retro SD-WAN")


@app.route("/api/phones/xmlurls", methods=["GET", "POST"])
def api_phones_xmlurls():
    """GET the service URLs (for the UI to show), POST to point SCCP phones
    at them via telephony-service. The SIP families carry these URLs in
    their own config files, so they pick them up on the next file push."""
    s = load_settings()
    idle = _idle_seconds(s)
    urls = phonesmod.xml_service_urls(_app_url(), idle)
    if request.method == "GET":
        return jsonify({"urls": urls, "apps": XML_APPS,
                        "idle_seconds": idle,
                        "idle_text": s["phones"].get("idle_text", ""),
                        "top_text": s["phones"].get("top_text", ""),
                        "sccp": bool(parsed_or_refresh(
                            req_device("router"))["telephony_service"])})
    dev = req_device("router")
    body = request.json or {}
    cmds = phonesmod.generate_sccp_service_urls(
        _app_url(), idle, remove=bool(body.get("remove")))
    if body.get("preview"):
        return jsonify({"commands": cmds})
    results, errors = hub.session(dev).apply_config(cmds, timeout=60)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "urls": urls,
                    "results": results, "errors": errors})


@app.route("/api/phones/screenart", methods=["GET", "POST"])
def api_phones_screenart():
    """VVX wallpaper / screensaver images, uploaded from the browser and
    fitted to the phone's 480x272 (letterboxed via ImageMagick when it's
    installed; stored as-is with a warning when it isn't)."""
    import shutil as _sh
    s = load_settings()
    ph = s["phones"]
    if request.method == "GET":
        return jsonify({
            "vvx_background": ph.get("vvx_background", ""),
            "vvx_screensaver_min": ph.get("vvx_screensaver_min", 0),
            "has_ssaver": os.path.exists(
                os.path.join(MEDIA_DIR, "vvx-ssaver.jpg")),
        })
    kind = request.form.get("kind")
    if kind not in ("bg", "ssaver"):
        return api_error("kind must be bg or ssaver", 400)
    f = request.files.get("image")
    if f is None or not f.filename:
        return api_error("no image uploaded", 400)
    target = "vvx-bg.jpg" if kind == "bg" else "vvx-ssaver.jpg"
    pad = "#101418" if kind == "bg" else "black"
    # both surfaces are the full 480x272 panel now: wallpaper behind the
    # Lines view, and picture-frame screensaver images destined for the
    # USB stick (the phone slideshow is genuinely full-screen)
    size = "480x272"
    tmp = os.path.join(MEDIA_DIR, ".upload.tmp")
    f.save(tmp)
    warn = None
    magick = _sh.which("magick") or _sh.which("convert")
    if magick:
        r = subprocess.run(
            [magick, tmp, "-resize", size, "-background", pad,
             "-gravity", "center", "-extent", size, "-quality", "92",
             os.path.join(MEDIA_DIR, target)],
            capture_output=True, text=True, timeout=60)
        os.unlink(tmp)
        if r.returncode != 0:
            return api_error(f"image conversion failed: {r.stderr[:200]}", 400)
    else:
        os.replace(tmp, os.path.join(MEDIA_DIR, target))
        warn = ("ImageMagick not installed — stored unresized; the phone "
                "wants 480x272 JPEG")
    if kind == "bg":
        ph["vvx_background"] = target
        save_settings(s)
    nxt = ("Push provisioning files, then reboot the VVX" if kind == "bg"
           else "copy media/vvx-ssaver.jpg onto the USB stick in the VVX")
    return jsonify({"ok": True, "file": target, "warning": warn,
                    "next": nxt})


@app.route("/api/prov/spadir.xml")
def api_prov_spadir_menu():
    return Response(
        phonesmod.spa_directory_menu(_load_directory(), _app_url()),
        mimetype="text/xml")


@app.route("/api/prov/spadir-<int:page>.xml")
def api_prov_spadir_page(page):
    return Response(
        phonesmod.spa_directory_page(_load_directory(), max(0, page)),
        mimetype="text/xml")


@app.route("/api/prov/<path:fname>")
def api_prov_file(fname):
    dev = hub.default_id("router")
    parsed = parsed_or_refresh(dev)
    files = _prov_files(parsed, app_url=_app_url())
    if fname not in files:
        return api_error(f"no provisioning file {fname!r}", 404)
    return Response(files[fname], mimetype="text/plain")


@app.route("/api/phones/pushfiles", methods=["POST"])
def api_phones_pushfiles():
    """Have the router pull the generated files into flash over HTTP,
    then serve them via its own TFTP server for the phones."""
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    sess = hub.session(dev)
    files = _prov_files(parsed)

    # the router reaches this app at the local IP of our session socket
    app_ip = None
    if sess.transport and hasattr(sess.transport, "local_ip"):
        app_ip = sess.transport.local_ip()
    app_ip = (request.json or {}).get("app_ip") or app_ip
    if not app_ip:
        return api_error("can't determine this app's IP as seen from the "
                         "router — connect via telnet/ssh or pass app_ip", 400)
    port = load_settings()["listen"]["port"]

    pushed, errors = [], []
    for fname in files:
        out = sess.run(
            f"copy http://{app_ip}:{port}/api/prov/{fname} "
            f"flash:{fname}\n\n", timeout=60)
        if re.search(r"[Ee]rror|% ", out) and "bytes copied" not in out:
            errors.append({"file": fname, "output": out.strip()[-300:]})
        else:
            pushed.append(fname)
    # the VVX wallpaper rides along: a binary from media/, served over
    # /api/media/, landing on flash root under its own name
    bg = (load_settings().get("phones", {}).get("vvx_background") or "").strip()
    if bg and os.path.exists(os.path.join(MEDIA_DIR, bg)):
        out = sess.run(
            f"copy http://{app_ip}:{port}/api/media/{bg} flash:{bg}\n\n",
            timeout=120)
        if re.search(r"[Ee]rror|% ", out) and "bytes copied" not in out:
            errors.append({"file": bg, "output": out.strip()[-300:]})
        else:
            pushed.append(bg)
            files[bg] = True   # so tftp_serve_commands lists it too
    cmds = phonesmod.tftp_serve_commands(files, parsed["tftp_server_files"])
    if cmds:
        sess.apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "pushed": pushed, "errors": errors,
                    "tftp_commands": cmds})


@app.route("/api/phones/reboot", methods=["POST"])
def api_phones_reboot():
    """Power-cycle a phone by MAC: locate its switch port via CDP, bounce PoE."""
    mac = (request.json or {}).get("mac", "")
    flat = phonesmod.mac_flat(mac)
    sw = hub.default_id("switch")
    sess = hub.session(sw)
    cdp = sess.run("show cdp neighbors detail", timeout=60)
    port = next((f["switch_port"] for f in phonesmod.parse_cdp_phones(cdp)
                 if f["mac"] and phonesmod.mac_flat(f["mac"]) == flat), None)
    if not port:
        # CDP entries age out on idle phones; the MAC table remembers longer
        dotted = f"{flat[0:4]}.{flat[4:8]}.{flat[8:12]}"
        mac_out = sess.run(f"show mac address-table | include {dotted}",
                           timeout=30)
        m = re.search(r"(Gi\S+|Te\S+|Fa\S+)\s*$", mac_out.strip().splitlines()[-1]
                      if mac_out.strip() else "")
        if m:
            port = m.group(1)
    if not port:
        return api_error(f"couldn't find {mac} on the switch (CDP or MAC "
                         "table) — is it plugged in and powered?", 404)
    short = port.replace("GigabitEthernet", "Gi")
    for state in ("never", "auto"):
        cmds = switchmod.generate_port_commands(short, {"poe": state})
        _, errors = sess.apply_config(cmds)
        if errors:
            return jsonify({"ok": False, "port": short, "errors": errors})
        if state == "never":
            # dwell with power off — phones ride through a sub-second blip
            time.sleep(4)
    return jsonify({"ok": True, "port": short})


DIRECTORY_PATH = os.path.join(DATA_DIR, "directory.json")
_EXT_PREV = {}  # last dashboard state per extension (for sticky "failed")


def _load_directory():
    if os.path.exists(DIRECTORY_PATH):
        with open(DIRECTORY_PATH) as f:
            return json.load(f)
    return []


@app.route("/api/phones/directory", methods=["GET", "POST"])
def api_phones_directory():
    if request.method == "POST":
        body = request.json or {}
        entries = body.get("entries", [])
        if not isinstance(entries, list):
            return api_error("entries must be a list", 400)
        clean = []
        for e in entries:
            num = str(e.get("number", "")).strip()
            if re.match(r"^[0-9*#]{1,16}$", num):
                clean.append({"number": num,
                              "first": str(e.get("first", ""))[:60],
                              "last": str(e.get("last", ""))[:60]})
        with open(DIRECTORY_PATH, "w") as f:
            json.dump(clean, f, indent=1)
        return jsonify({"ok": True, "count": len(clean),
                        "skipped": len(entries) - len(clean)})
    return jsonify({"entries": _load_directory()})


def _ext_grid(dev, parsed, sess, sip=True):
    """What every extension of a router is doing right now, for the dashboard
    and the show map. -> (extensions, the answers it came from)"""
    vp_raw = sess.run("show voice port summary", timeout=60)
    vp = phonesmod.parse_voice_port_summary(vp_raw)
    calls_raw = sess.run("show call active voice brief", timeout=60)
    calls = phonesmod.parse_active_calls_brief(calls_raw)
    _note_lines(dev, vp_raw, calls_raw)
    reg_raw = sess.run("show sip-ua status registrar", timeout=60) if sip else ""
    regs = phonesmod.parse_sip_registrar(reg_raw)
    call_states = phonesmod.parse_voice_call_summary(
        sess.run("show voice call summary", timeout=60))
    eph = {}
    if parsed.get("ephones"):
        eph = phonesmod.parse_ephone_status(
            sess.run("show ephone", timeout=60))
    grid = phonesmod.build_extension_grid(parsed, vp, calls, regs, eph,
                                          call_states)
    # sticky "failed": a handset still off-hook after its call ended, OR
    # off-hook for 20s+ without ever reaching a call (reorder/howler), shows
    # red until the caller hangs up. Reorder itself is too transient to poll.
    now = time.time()
    for x in grid:
        prev_state, since = _EXT_PREV.get((dev, x["number"]), (None, now))
        if x["kind"] == "analog" and x["state"] == "offhook":
            if prev_state in ("connected", "failed"):
                x["state"] = "failed"
            elif prev_state == "offhook" and now - since > 20:
                x["state"] = "failed"
        keep_since = since if x["state"] == prev_state else now
        _EXT_PREV[dev, x["number"]] = (x["state"], keep_since)

    lines = _lines.get(dev)
    for x in grid:
        if x["kind"] == "analog":
            x["line"] = lines.get(x["where"])
        elif x["state"] != "unregistered":
            x["line"] = {"device": "phone", "how": "registered", "at": None, "tested": None}
    return grid, {"ports": vp_raw, "calls": calls, "states": call_states, "regs": regs, "reg_raw": reg_raw}


@app.route("/api/phones/status")
def api_phones_status():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    sess = hub.session(dev)
    grid, got = _ext_grid(dev, parsed, sess)
    vp_raw, calls, call_states, regs, reg_raw = (got[k] for k in ("ports", "calls", "states", "regs", "reg_raw"))

    # PRI timeslot picture
    pri_slots = None
    ctrl = next((c for c in parsed["controllers"] if c.get("pri_group")
                 or c.get("channel_groups")), None)
    if ctrl:
        isdn = phonesmod.parse_isdn_service(
            sess.run("show isdn service", timeout=30)) if ctrl.get("pri_group") else {}
        busy = phonesmod.busy_channels_from_call_summary(call_states, ctrl["id"])
        pri_slots = {"controller": ctrl["id"],
                     "slots": phonesmod.pri_slot_map(ctrl, isdn, busy)}
        # somebody's on the trunk — one extra command tells us who
        if any(s["busy"] and s["kind"] == "b" for s in pri_slots["slots"]):
            try:
                legs = trunkmod.parse_active_brief(
                    sess.run("show call active voice brief", timeout=30))
                asm = trunkmod.assemble(legs, ctrl["id"])
                for s in pri_slots["slots"]:
                    c = asm["slots"].get(s["n"])
                    if c and s["kind"] == "b":
                        s["call"] = {"calling": c["calling"],
                                     "called": c["called"],
                                     "dir": c.get("trunk_dir"),
                                     "dur": c["dur"]}
            except Exception:
                pass       # occupancy still shows; numbers are best-effort

    # opportunistic sweep of recent history: feeds the dashboard ticker AND
    # keeps the billing store current while anyone watches the dashboard
    recent = []
    try:
        legs = cdrmod.parse_call_records(
            sess.run("show call history voice last 10", timeout=60))
        store.ingest(legs)
        s = load_settings()
        recent = store.calls(s["billing"]["rate_per_minute"],
                             s["billing"].get("minimum_sec", 0))[:15]
    except Exception:
        pass

    # SIP trunk tile: shown whenever a trunk is configured, even if it's
    # not enabled yet. Health = egress interface + live calls on 910/911.
    trunk_status = None
    st_cfg = load_settings().get("sip_trunk", {})
    if st_cfg.get("target") or st_cfg.get("enabled"):
        if not st_cfg.get("enabled"):
            trunk_status = {"target": st_cfg.get("target", ""),
                            "state": "off", "note": "not enabled", "calls": 0}
        else:
            tags = {dialplanmod.TAG_OUTSIDE + 10,
                    dialplanmod.TAG_OUTSIDE + 11}
            n_calls = sum(1 for legs in calls.values()
                          if any(l["peer_tag"] in tags for l in legs))
            state, note = "idle", ""
            egress = (st_cfg.get("egress") or "").strip()
            if egress:
                ip = oper = None
                for line in sess.run("show ip interface brief",
                                     timeout=30).splitlines():
                    parts = line.split()
                    if len(parts) >= 6 and parts[0] == egress:
                        ip = parts[1] if parts[1] != "unassigned" else None
                        oper = parts[-1]
                if oper != "up":
                    state = "failed"
                    note = f"{egress.split('Ethernet')[-1]} down"
                elif not ip:
                    state, note = "failed", "no DHCP lease"
                else:
                    note = ip
            if state != "failed" and st_cfg.get("register", True) \
                    and st_cfg.get("username"):
                reg = None
                for line in sess.run("show sip-ua register status",
                                     timeout=30).splitlines():
                    mm = re.match(r"^(\S+)\s+\S+\s+\d+\s+(yes|no)\b",
                                  line.strip())
                    if mm and mm.group(1) == st_cfg["username"]:
                        reg = mm.group(2) == "yes"
                if reg is True:
                    note = "registered" + (f" · {note}" if note else "")
                else:
                    state = "failed"
                    note = "NOT registered"
            if state != "failed" and n_calls:
                state = "connected"
            trunk_status = {"target": st_cfg.get("target", ""),
                            "state": state, "note": note, "calls": n_calls}

    resp = {"extensions": grid, "pri": pri_slots, "recent": recent,
            "sip_trunk": trunk_status, "check": _line_checks.get(dev),
            "phone_lines": bool(linemod.fxs_ports(vp_raw))}
    if request.values.get("debug"):
        resp["_debug"] = {"reg_raw": reg_raw[:500], "regs": regs}
    return jsonify(resp)


# ---------------- which lines have a phone on them ----------------

_lines = linemod.Marks(os.path.join(DATA_DIR, "lines.json"))
_line_checks = {}              # device -> progress of its latest check
_line_checks_lock = threading.Lock()


def _modem_numbers():
    """What modems answer: the Total Control in Call Audit's list of outside
    systems, and the lines already known to have a modem."""
    out = _lines.modem_numbers()
    for x in load_settings()["call_audit"].get("systems") or []:
        if x.get("id") == "total-control" or re.search(r"(?i)total control|modem", x.get("name") or ""):
            try:
                out.update(auditmod.parse_numbers(x.get("numbers")))
            except ValidationError:
                pass
    return out


def _note_lines(dev, ports_raw, calls_raw):
    """Mark the lines that are in use right now. -> does it have phone lines"""
    ports = linemod.fxs_ports(ports_raw)
    if any(p["offhook"] for p in ports.values()):
        calls = trunkmod.assemble(trunkmod.parse_active_brief(calls_raw))["calls"]
        for port, u in linemod.users(ports, calls, _modem_numbers()).items():
            _lines.used(dev, port, **u)
    return bool(ports)


class LineWatcher:
    """Asks every router which phone lines are off the hook, whether or not
    anyone has a dashboard open: a call is easily over before somebody looks."""

    def __init__(self):
        self.not_before = {}         # device -> when to ask again (no answer, no phone lines)
        self._thread = threading.Thread(target=self._loop, name="lines", daemon=True)

    def start(self):
        self._thread.start()

    def look(self, dev):
        try:
            sess = hub.session(dev)
            ports = sess.run("show voice port summary", timeout=30)
            calls = (sess.run("show call active voice brief", timeout=30)
                     if any(p["offhook"] for p in linemod.fxs_ports(ports).values()) else "")
            if not _note_lines(dev, ports, calls):
                self.not_before[dev] = time.time() + 600
        except Exception as e:            # off, or out of reach: the Devices tab says so
            # a wrong password isn't tried over and over: that looks like a break-in
            refused = re.search(r"(?i)login|password", str(e))
            self.not_before[dev] = time.time() + (86400 if refused else 300)

    def _loop(self):
        time.sleep(20)                    # let the app settle after a restart first
        while True:
            t0, wait = time.time(), 20
            try:
                s = load_settings()
                wait = max(10, int(s["monitoring"].get("lines_sec", 20)))
                if s["monitoring"].get("background", True) and not _twin.quiet():
                    due = [d["id"] for d in ios_devices(s) if d.get("role") == "router"
                           and self.not_before.get(d["id"], 0) <= t0]
                    threads = [threading.Thread(target=self.look, args=(d,), daemon=True) for d in due]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(60)
            except Exception as e:
                print(f"[lines] {e}", flush=True)
            time.sleep(max(1.0, wait - (time.time() - t0)))


_line_watcher = LineWatcher()


# ---------------- show maps: the floor plan, tables lit by their lines ----------------

_showmaps = showmapmod.Store(os.path.join(DATA_DIR, "showmap.json"))


def _router_configs():
    """(device, parsed config) of every router, as far as known: nobody is asked."""
    for d in ios_devices():
        if d.get("role") != "router":
            continue
        parsed = (hub.dev_state(d["id"]) or {}).get("parsed")
        if not parsed and (vers := _backups.versions(d["id"])):
            parsed = parse_running_config(_backups.read(d["id"], vers[-1]["id"]))
        if parsed:
            yield d, parsed


class ShowWatcher:
    """Reads the routers that serve the tables of a map, only while somebody
    looks at one, and once for however many browsers do."""
    EVERY, KEEP = 2.0, 15         # seconds between readings; without a look before it stops
    WHO = 60                      # seconds between looks at which router has which number

    def __init__(self):
        self.lock = threading.Lock()
        self.seen, self.threads = 0.0, {}
        self.asked, self.asked_at, self.devs = None, 0.0, set()
        self.got = {}             # device -> {at, error, numbers: {number: extension}}

    @staticmethod
    def lines():
        """[(device, number, description)] of every analog line and phone."""
        return [(d["id"], x["number"], x["label"]) for d, parsed in _router_configs()
                for x in phonesmod.build_extension_grid(parsed, {}, {}, {}, {}, {})]

    def look(self, numbers):
        """-> {device: its latest reading}, for the devices that have these numbers"""
        with self.lock:
            self.seen = now = time.time()
            if now - self.asked_at > self.WHO or numbers != self.asked:
                self.asked, self.asked_at, self.devs = numbers, now, {d for d, n, _ in self.lines() if n in numbers}
            for dev in self.devs:
                if not (self.threads.get(dev) and self.threads[dev].is_alive()):
                    self.threads[dev] = threading.Thread(target=self._loop, args=(dev,), daemon=True)
                    self.threads[dev].start()
            return {d: self.got.get(d) for d in self.devs}

    def read(self, dev):
        try:
            parsed = parsed_or_refresh(dev)
            sip = bool(parsed.get("voice_register_pools") or parsed.get("ephones"))
            grid, _ = _ext_grid(dev, parsed, hub.session(dev), sip=sip)
            self.got[dev] = {"at": time.time(), "error": None, "numbers": {x["number"]: x for x in grid}}
        except Exception as e:
            self.got[dev] = {**(self.got.get(dev) or {"at": None, "numbers": {}}), "error": str(e)}

    def _loop(self, dev):
        while time.time() - self.seen < self.KEEP and dev in self.devs:
            t0 = time.time()
            self.read(dev)
            wait = self.EVERY if not self.got[dev]["error"] else 10
            time.sleep(max(.5, wait - (time.time() - t0)))


_show_watcher = ShowWatcher()


@app.route("/map")
def page_showmap():
    return send_from_directory(app.static_folder, "showmap.html")


@app.route("/api/showmap")
def api_showmap():
    """?id= a map, else the one saved last."""
    return jsonify({"maps": _showmaps.list(), "map": _showmaps.get(request.args.get("id"))})


def _map_code():
    """Changes with the page's own files: an open map then knows it's outdated."""
    return "-".join(str(int(os.path.getmtime(os.path.join(app.static_folder, f))))
                    for f in ("showmap.html", "showmap.css", "showmap.js", "wiring.js", "mapmerge.js"))


@app.route("/api/showmap/live")
def api_showmap_live():
    m = _showmaps.get(request.args.get("id"))
    if not m:
        return api_error("no such map", 404)
    pods = {p["id"]: p for p in m["pods"]}
    wanted = showmapmod.numbers_on(m["tables"], pods)
    got, names = _show_watcher.look(_showmaps.numbers()), {d["id"]: d["name"] for d in load_settings()["devices"]}
    numbers = {}
    for dev, r in got.items():
        for n, x in ((r or {}).get("numbers") or {}).items():
            if n in wanted:
                numbers[n] = {**x, "router": names.get(dev), "stale": bool(r["error"])}
    for dev, n, label in _show_watcher.lines() if not all(r and r["at"] for r in got.values()) else []:
        if n in wanted and n not in numbers:            # not read yet
            numbers[n] = {"number": n, "label": label, "state": "wait", "router": names.get(dev), "stale": False}
    return jsonify({"code": _map_code(), "numbers": numbers, "routers": [
        {"name": names.get(d), "error": (r or {}).get("error"), "read": bool(r)} for d, r in got.items()]})


@app.route("/api/showmap/prefix")
def api_showmap_prefix():
    return jsonify({"prefix": showmapmod.prefix_for(request.args.get("name"), [(n, d) for _, n, d in _show_watcher.lines()])})


@app.route("/api/showmap/import", methods=["POST"])
def api_showmap_import():
    f = request.files.get("file")
    if not f or not f.filename:
        return api_error("no file came along", 400)
    raw = f.read(20_000_001)
    if len(raw) > 20_000_000:
        return api_error("that drawing is over 20 MB", 400)
    if raw[:4] == b"AC10" or f.filename.lower().endswith(".dwg"):
        return api_error("that's a DWG file; save the drawing as DXF first", 400)
    return jsonify({"drawings": showmapmod.drawings(raw.decode("utf-8", "replace"),
                                                    [(n, d) for _, n, d in _show_watcher.lines()])})


@app.route("/api/showmap/save", methods=["POST"])
def api_showmap_save():
    b = request.json or {}
    try:
        m = _showmaps.save(b.get("map"), b.get("id"), b.get("rev"))
    except showmapmod.Newer as e:                # the page merges both and saves again
        return api_error(str(e), 409)
    print(f"[showmap] {g.user['name'] if g.user else 'someone'} saved {m['name']}: {len(m['tables'])} tables", flush=True)
    return jsonify({"map": m, "maps": _showmaps.list()})


@app.route("/api/showmap/delete", methods=["POST"])
def api_showmap_delete():
    mid = (request.json or {}).get("id")
    _showmaps.delete(mid)
    print(f"[showmap] {g.user['name'] if g.user else 'someone'} deleted {mid}", flush=True)
    return jsonify({"maps": _showmaps.list()})


# ---------------- telephone directories, to edit and print ----------------

_phonebooks = phonebookmod.Store(os.path.join(DATA_DIR, "phonebook.json"))


@app.route("/directory")
def page_phonebook():
    return send_from_directory(app.static_folder, "directory.html")


@app.route("/api/phonebook")
def api_phonebook():
    """?id= a directory, else the one saved last. With the tables of every show map."""
    maps = [_showmaps.get(m["id"]) for m in _showmaps.list()]
    maps.sort(key=lambda m: -m["saved"])
    return jsonify({"books": _phonebooks.list(), "book": _phonebooks.get(request.args.get("id")),
                    "maps": [{"id": m["id"], "name": m["name"], "pods": phonebookmod.tables_of(m)} for m in maps]})


@app.route("/api/phonebook/known")
def api_phonebook_known():
    """Every number the routers and the phone system answer."""
    return jsonify({"numbers": phonebookmod.known([(d["name"], parsed) for d, parsed in _router_configs()], _pbx.read(), _showmaps.numbers())})


@app.route("/api/phonebook/save", methods=["POST"])
def api_phonebook_save():
    b = request.json or {}
    try:
        book = _phonebooks.save(b.get("book"), b.get("id"), b.get("rev"))
    except showmapmod.Newer as e:
        return api_error(str(e), 409)
    print(f"[directory] {g.user['name'] if g.user else 'someone'} saved {book['name']}", flush=True)
    return jsonify({"book": book, "books": _phonebooks.list()})


@app.route("/api/phonebook/delete", methods=["POST"])
def api_phonebook_delete():
    bid = (request.json or {}).get("id")
    _phonebooks.delete(bid)
    print(f"[directory] {g.user['name'] if g.user else 'someone'} deleted {bid}", flush=True)
    return jsonify({"books": _phonebooks.list()})


def _run_line_check(dev, job):
    """The battery test on every phone line of one router, in the background."""
    seen = {}
    try:
        sess = hub.session(dev)
        sess.retry_now()
        ports = linemod.fxs_ports(sess.run("show voice port summary", timeout=60))
        todo = [p for p, x in ports.items() if x["up"]]
        job["total"] = len(todo)
        if not todo:
            raise linemod.CantTest("it has no phone lines that are switched on", whole=True)
        for port in todo:
            job["port"] = port
            try:
                got = linemod.check_line(sess, port, seen)
            except linemod.CantTest as e:
                if e.whole:
                    raise
                job["reason"], got = str(e), "skipped"
            if got == "in use":
                now = linemod.fxs_ports(sess.run(f"show voice port summary | include {port} "))
                if now.get(port, {}).get("offhook"):
                    _lines.used(dev, port)
            elif got in ("heard", "empty"):
                _lines.tested(dev, port, got == "heard")
            job[got.replace(" ", "_")] += 1
            job["done"] += 1
            time.sleep(.1)                  # a turn for the dashboards
    except linemod.CantTest as e:
        job["cant"] = str(e)
    except Exception as e:
        job["error"] = str(e)
    finally:
        job.update(running=False, port=None, finished=time.time())


@app.route("/api/phones/check", methods=["GET", "POST"])
def api_phones_check():
    """POST: look for phones on the router's lines. GET: how far that is."""
    dev = req_device("router")
    if request.method == "GET":
        return jsonify({"check": _line_checks.get(dev)})
    if hub.device_conf(dev).get("role") != "router":
        return api_error("only routers have phone lines", 400)
    with _line_checks_lock:
        if (_line_checks.get(dev) or {}).get("running"):
            return api_error("already checking this router", 409)
        job = {"running": True, "started": time.time(), "finished": None, "port": None,
               "done": 0, "total": 0, "heard": 0, "empty": 0, "in_use": 0, "unsure": 0,
               "skipped": 0, "reason": None, "cant": None, "error": None}
        _line_checks[dev] = job
    threading.Thread(target=_run_line_check, args=(dev, job), daemon=True).start()
    return jsonify({"ok": True, "check": job})


@app.route("/api/phones/check/clear", methods=["POST"])
def api_phones_check_clear():
    """Forget what was plugged in where (the gear moved)."""
    dev = req_device("router")
    if (_line_checks.get(dev) or {}).get("running"):
        return api_error("wait for the check to finish", 409)
    _lines.clear(dev)
    _line_checks.pop(dev, None)
    return jsonify({"ok": True})


@app.route("/api/voiceports/bulk", methods=["POST"])
def api_voiceports_bulk():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    body = request.json or {}
    cmds, notes = phonesmod.generate_bulk_numbers(
        parsed, body.get("ports", []), body.get("start_number", ""),
        body.get("label_prefix", ""))
    if body.get("preview"):
        return jsonify({"commands": cmds, "notes": notes})
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "notes": notes,
                    "results": results, "errors": errors})


# ---------------- TCL IVR ----------------

MEDIA_DIR = os.path.join(BASE, "media")


def _list_local_media():
    out = []
    for root, _dirs, files in os.walk(MEDIA_DIR):
        for f in sorted(files):
            full = os.path.join(root, f)
            rel = os.path.relpath(full, MEDIA_DIR).replace(os.sep, "/")
            out.append({"name": rel, "size": os.path.getsize(full),
                        "flash_path": ivrmod.flash_path_for(rel)})
    return out


@app.route("/api/media/<path:fname>")
def api_media_file(fname):
    return send_from_directory(MEDIA_DIR, fname)


@app.route("/api/ivr")
def api_ivr():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    sess = hub.session(dev)
    flash = ivrmod.parse_flash_listing(
        sess.run("dir /recursive flash:", timeout=60))
    free = None
    m = re.search(r"\((\d+) bytes free\)",
                  sess.run("dir flash: | include free", timeout=60) or "")
    if m:
        free = int(m.group(1))
    local = _list_local_media()
    for f in local:
        f["on_flash"] = f["flash_path"] in flash \
            and flash[f["flash_path"]] == f["size"]
    ours = {f["flash_path"]: f["name"] for f in local}
    apps = ivrmod.parse_applications(parsed["raw"])
    for a in apps:             # a service without its files answers and stays silent
        a["missing"] = [{"path": p, "name": ours.get(p)} for p in ivrmod.files_of(a) if p not in flash]
    return jsonify({
        "apps": apps,
        "numbers": ivrmod.ivr_peers(parsed),
        "media": local,
        "flash_free": free,
    })


@app.route("/api/ivr/push", methods=["POST"])
def api_ivr_push():
    files = (request.json or {}).get("files", [])
    if not files:
        return api_error("no files selected", 400)
    pushed, errors = _ivr_copy(hub.session(req_device("router")), files)
    return jsonify({"ok": not errors, "pushed": pushed, "errors": errors})


def _ivr_copy(sess, files):
    """Let the router fetch files of the media folder. -> (flash paths, errors)"""
    local = {f["name"]: f for f in _list_local_media()}
    app_ip = sess.transport.local_ip() if hasattr(sess.transport, "local_ip") \
        else None
    if not app_ip:
        raise ValidationError("connect to the router via telnet/ssh so it can "
                              "reach this app over the network")
    port = load_settings()["listen"]["port"]

    # make sure flash:media/en exists if any en/ files are coming
    if any(f.startswith("en/") for f in files):
        for d in ("media", "media/en"):
            out = sess.run(f"mkdir flash:{d}", timeout=30)
            # "%Error ... File exists" is fine
    pushed, errors = [], []
    for name in files:
        if name not in local:
            errors.append({"file": name, "output": "not in media folder"})
            continue
        flash_path = local[name]["flash_path"]
        url = f"http://{app_ip}:{port}/api/media/{name}"
        out = sess.run(f"copy {url} flash:{flash_path}", timeout=300)
        if "bytes copied" in out or "OK" in out:
            pushed.append(flash_path)
        else:
            errors.append({"file": name, "output": out.strip()[-300:]})
    return pushed, errors


@app.route("/api/ivr/upload", methods=["POST"])
def api_ivr_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return api_error("no file uploaded", 400)
    name = re.sub(r"[^\w.-]", "_", os.path.basename(f.filename))
    base, ext = os.path.splitext(name)
    os.makedirs(MEDIA_DIR, exist_ok=True)
    if ext.lower() in (".au", ".tcl"):
        f.save(os.path.join(MEDIA_DIR, name))
        return jsonify({"ok": True, "name": name, "converted": False})
    # anything else: convert to 8kHz mono u-law Sun AU via ffmpeg
    tmp = os.path.join(DATA_DIR, "upload" + ext)
    f.save(tmp)
    dst = os.path.join(MEDIA_DIR, base + ".au")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", tmp, "-ar", "8000", "-ac", "1",
             "-acodec", "pcm_mulaw", "-f", "au", dst],
            check=True, capture_output=True, timeout=120)
    except subprocess.CalledProcessError as e:
        return api_error("ffmpeg conversion failed: "
                         + e.stderr.decode()[-300:], 400)
    finally:
        os.unlink(tmp)
    return jsonify({"ok": True, "name": base + ".au", "converted": True,
                    "size": os.path.getsize(dst)})


@app.route("/api/ivr/app", methods=["POST"])
def api_ivr_app():
    dev = req_device("router")
    body = request.json or {}
    cmds = ivrmod.generate_app_commands(body.get("app", {}),
                                        delete=body.get("delete", False))
    if body.get("preview"):
        return jsonify({"commands": cmds})
    sess, copied, lost = hub.session(dev), [], []
    if not body.get("delete"):         # its files first: without them it answers and stays silent
        conf = {**body.get("app", {}), "script": cmds[1].split()[-1]}
        flash = ivrmod.parse_flash_listing(sess.run("dir /recursive flash:", timeout=60))
        ours = {f["flash_path"]: f["name"] for f in _list_local_media()}
        need = ivrmod.files_of(conf) + ([p for p in ours if p.startswith("media/en/")] if conf.get("english") else [])
        need = [p for p in need if p not in flash]
        lost = [{"command": f"flash:/{p}", "output": "not on the router, and not in the media folder either"}
                for p in need if p not in ours]
        if have := [ours[p] for p in need if p in ours]:
            copied, failed = _ivr_copy(sess, have)
            lost += [{"command": f"copy {x['file']}", "output": x["output"]} for x in failed]
    results, errors = sess.apply_config(cmds)
    # param warnings ("has not been registered under ... namespace") are benign
    errors = lost + [e for e in errors if "has not been registered" not in e["output"]]
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds, "copied": copied,
                    "results": results, "errors": errors})


@app.route("/api/ivr/number", methods=["POST"])
def api_ivr_number():
    dev = req_device("router")
    parsed = parsed_or_refresh(dev)
    body = request.json or {}
    cmds = ivrmod.generate_number_commands(parsed, body.get("number"),
                                           body.get("service"),
                                           delete=body.get("delete", False))
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


@app.route("/api/ivr/reload", methods=["POST"])
def api_ivr_reload():
    dev = req_device("router")
    body = request.json or {}
    sess = hub.session(dev)
    outputs = {}
    if body.get("app"):
        if not ivrmod.NAME_RE.match(body["app"]):
            return api_error("bad app name", 400)
        outputs["app"] = sess.run(
            f"call application voice load {body['app']}", timeout=60)
    if body.get("file"):
        fp = body["file"]
        if not re.match(r"^[\w./-]+$", fp):
            return api_error("bad file path", 400)
        if not fp.startswith("flash:"):
            fp = "flash:/" + fp.lstrip("/")
        outputs["file"] = sess.run(f"audio-prompt load {fp}", timeout=60)
    return jsonify({"ok": True, "outputs": outputs})


# ---------------- security ----------------

@app.route("/api/security")
def api_security():
    dev = req_device()
    parsed = parsed_or_refresh(dev)
    conf = hub.device_conf(dev)
    return jsonify({"device": dev, "audit": secmod.audit(parsed),
                    "host": (conf.get("ssh") or {}).get("host")
                            or conf.get("telnet", {}).get("host", "")})


@app.route("/api/security/apply", methods=["POST"])
def api_security_apply():
    dev = req_device()
    body = request.json or {}
    section = body.get("section")
    if section == "passwords":
        cmds = secmod.generate_password_commands(body.get("what", {}))
    elif section == "ssh":
        parsed = parsed_or_refresh(dev)
        aud = secmod.audit(parsed)
        have_keys = secmod.has_ssh_keys(hub.session(dev).run("show ip ssh", timeout=30),
                                        hub.session(dev).run("show crypto key mypubkey rsa", timeout=30))
        cmds = secmod.generate_ssh_commands(
            body.get("domain") or aud.get("domain_name"),
            modulus=body.get("modulus", 2048),
            transport=body.get("transport", "ssh telnet"),
            need_domain=not aud.get("domain_name") or bool(body.get("domain")),
            have_keys=have_keys)
    elif section == "acl":
        if body.get("remove"):
            cmds = secmod.generate_acl_remove()
        else:
            cmds = secmod.generate_acl_commands(body.get("subnets", []))
    elif section == "harden":
        cmds = secmod.generate_harden_commands(body.get("opts", {}))
    else:
        return api_error(f"unknown section {section!r}", 400)
    if body.get("preview"):
        return jsonify({"commands": cmds})
    # key generation is slow on a 2851
    results, errors = hub.session(dev).apply_config(cmds, timeout=180)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


@app.route("/api/security/login", methods=["GET", "POST"])
def api_security_login():
    """One local login for every router and switch, one device per request.
    GET: the devices. POST {router, user, preview}: its users now, and which
    would go. Without preview, {password, enable} too: changed, tried, saved
    (router/logins.py). A Total Control isn't one of them: its list of users is
    also who may dial in."""
    if no := _need_admin():
        return no
    gear = [d for d in ios_devices() if d.get("role") in ("router", "switch") and _dev_host(d)]
    if request.method == "GET":
        return jsonify({"devices": [{"id": d["id"], "name": d.get("name") or d["id"]} for d in gear]})
    b = request.json or {}
    conf = next((d for d in gear if d["id"] == b.get("router")), None)
    if not conf:
        return api_error("no such router or switch", 400)
    dev, user, host = conf["id"], str(b.get("user") or "").strip(), _dev_host(conf)
    password, enable = str(b.get("password") or ""), bool(b.get("enable"))
    loginsmod.check(user, "preview-only" if b.get("preview") else password)
    sess = hub.session(dev)
    sess.retry_now()
    if b.get("preview"):
        return jsonify({"ok": True, **loginsmod.look(sess.run("show running-config", timeout=90), user)})
    new = {**conf, "login_username": user, "login_password": password}
    if enable:
        new["enable_password"] = password

    def sign_in():
        s = RouterSession(lambda: new)
        s.connect()
        return s

    def keep():
        with _new_login_lock:
            s = load_settings()
            for d in s["devices"]:
                if d["id"] == dev:
                    d.update({k: new.get(k, "") for k in ("login_username", "login_password", "enable_password")})
            save_settings(s)
    if _new_logins.setdefault(host, (user, password)) != (user, password):
        return api_error("this device's login is being changed already", 409)
    try:
        r = loginsmod.change(sess, user, password, enable, sign_in, keep)
    finally:
        _new_logins.pop(host, None)
    if not r["undone"]:
        hub.drop_session(dev)                # it is still signed in as the old user
    print(f"[login] {g.user['name']}: the login of {conf.get('name')} is now {user!r}" if r["ok"] else
          f"[login] {g.user['name']}: {conf.get('name')}: {r['error']}", flush=True)
    return jsonify(r)


@app.route("/api/account/webapp", methods=["POST"])
def api_account_webapp():
    """How this app is reached: HTTPS, and the address written into phones."""
    body = request.json or {}
    s = load_settings()
    restart = bool(body.get("https")) != bool(s["https"].get("enabled"))
    s["https"]["enabled"] = bool(body.get("https"))
    s["app_host"] = str(body.get("app_host") or "").strip()
    save_settings(s)
    return jsonify({"ok": True, "restart": restart})


@app.route("/api/dsp")
def api_dsp():
    """Installed PVDM modules + voice cards (inventory) and per-slot DSP
    group utilization."""
    dev = req_device("router")
    sess = hub.session(dev)
    modules = phonesmod.parse_inventory_voice(
        sess.run("show inventory", timeout=60))
    groups = phonesmod.parse_dsp_groups(
        sess.run("show voice dsp group all", timeout=60))
    return jsonify({"modules": modules, "groups": groups})


@app.route("/api/voiceports/plar", methods=["POST"])
def api_voiceports_plar():
    dev = req_device("router")
    body = request.json or {}
    cmds = generate_plar_commands(body.get("port", ""),
                                  number=body.get("number"),
                                  opx=bool(body.get("opx")),
                                  clear=bool(body.get("clear")),
                                  description=(body["description"]
                                               if "description" in body
                                               else None))
    results, errors = hub.session(dev).apply_config(cmds)
    refresh_state(dev)
    return jsonify({"ok": not errors, "commands": cmds,
                    "results": results, "errors": errors})


# ---------------- CDR / billing (router) ----------------

@app.route("/api/cdr")
def api_cdr():
    s = load_settings()
    calls = store.calls(rate_per_minute=s["billing"]["rate_per_minute"],
                        minimum_sec=s["billing"].get("minimum_sec", 0))
    total = round(sum(c["charge"] for c in calls), 2)
    return jsonify({"calls": calls, "total_charge": total,
                    "rate_per_minute": s["billing"]["rate_per_minute"],
                    "company": s["billing"].get("company", "N9TAX TELEPHONE COMPANY"),
                    "title": s["billing"].get("title", "STATEMENT OF CHARGES"),
                    "autopoll": s["cdr_autopoll"]})


def poll_cdr_once():
    dev = hub.default_id("router")
    hist = hub.session(dev).run("show call history voice", timeout=120)
    legs = cdrmod.parse_call_records(hist)
    return store.ingest(legs)


@app.route("/api/cdr/poll", methods=["POST"])
def api_cdr_poll():
    added = poll_cdr_once()
    return jsonify({"ok": True, "new_legs": added})


@app.route("/api/cdr/active")
def api_cdr_active():
    dev = req_device("router")
    out = hub.session(dev).run("show call active voice brief", timeout=60)
    return jsonify({"output": out})


@app.route("/api/cdr/clear", methods=["POST"])
def api_cdr_clear():
    store.clear()
    return jsonify({"ok": True})


def _expand_numbers(spec):
    """'3231, 3200-3205' -> ['3231','3200',...,'3205'] (cap 500)."""
    out = []
    for part in str(spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(\d+)-(\d+)$", part)
        if m and len(m.group(1)) == len(m.group(2)):
            a, b = int(m.group(1)), int(m.group(2))
            width = len(m.group(1))
            for n in range(min(a, b), max(a, b) + 1):
                out.append(str(n).zfill(width))
                if len(out) > 500:
                    raise ValidationError("range too large (max 500 numbers)")
        elif re.match(r"^[\d*#]+$", part):
            out.append(part)
        else:
            raise ValidationError(f"can't parse {part!r} — use 3231 or 3200-3299")
    return out


@app.route("/api/cdr/bill")
def api_cdr_bill():
    s = load_settings()
    numbers = _expand_numbers(request.values.get("numbers", ""))
    if not numbers:
        return api_error("give ?numbers=3231 or a range like 3200-3299", 400)
    # recipient names from the phone directory (owner — service)
    names = {}
    for e in _load_directory():
        disp = " — ".join(x for x in (e.get("last"), e.get("first")) if x)
        if disp:
            names.setdefault(e["number"], disp)
    text = store.bills_text(
        numbers,
        rate_per_minute=s["billing"]["rate_per_minute"],
        minimum_sec=s["billing"].get("minimum_sec", 0),
        company=s["billing"].get("company", "N9TAX TELEPHONE COMPANY"),
        title=s["billing"].get("title", "STATEMENT OF CHARGES"),
        names=names,
        include_unanswered=request.values.get("unanswered") == "1")
    return Response(text, mimetype="text/plain; charset=utf-8")


@app.route("/api/cdr/export.csv")
def api_cdr_export():
    s = load_settings()
    csv_text = store.export_csv(rate_per_minute=s["billing"]["rate_per_minute"])
    return Response(csv_text, mimetype="text/csv",
                    headers={"Content-Disposition":
                             "attachment; filename=call-billing.csv"})


# ---------------- config backups ----------------

_backups = backupmod.BackupStore(os.path.join(DATA_DIR, "backups"))
_backup_lock = threading.Lock()


def _backup_device(dev_id, keep):
    t = time.time()
    try:
        hub.session(dev_id).retry_now()
        raw = refresh_state(dev_id)["raw_config"]      # also refreshes the cached copy
        if not backupmod.looks_complete(raw):
            raise RouterError("the running-config came back incomplete (no 'end' line)")
        res = _backups.save(dev_id, raw, t, keep=keep)
        _backups.record(dev_id, last_attempt=t, last_ok=t, error=None,
                        **({"last_change": t} if res["changed"] else {}))
        return {"device": dev_id, "ok": True, **res}
    except Exception as e:
        _backups.record(dev_id, last_attempt=t, error=str(e))
        return {"device": dev_id, "ok": False, "error": str(e)}


def run_backups(ids=None):
    """Back up the given devices (all when None) in parallel. Only one run
    at a time; -> [per-device result] or None if a run is already going."""
    if not _backup_lock.acquire(blocking=False):
        return None
    try:
        s = load_settings()
        ids = ids or [d["id"] for d in ios_devices(s)]
        keep = int(s["backups"].get("keep", 100))
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(ids)))) as ex:
            results = list(ex.map(lambda d: _backup_device(d, keep), ids))
        _backups.record("_run", t=time.time(),
                        changed=[r["device"] for r in results if r.get("changed")],
                        failed=[r["device"] for r in results if not r["ok"]])
        return results
    finally:
        _backup_lock.release()


class BackupScheduler:
    """Runs the automatic backup when it's due (checked every minute)."""

    def __init__(self):
        self._thread = threading.Thread(target=self._loop, name="backups", daemon=True)

    def start(self):
        self._thread.start()

    @staticmethod
    def next_due(s=None):
        s = s or load_settings()
        b = s["backups"]
        if not b.get("enabled", True) or _twin.quiet():
            return None
        last = _backups.state().get("_run", {}).get("t", 0)
        return last + float(b.get("interval_hours", 24)) * 3600

    def _loop(self):
        time.sleep(90)            # let the app settle after a restart first
        while True:
            try:
                due = self.next_due()
                if due is not None and time.time() >= due:
                    print("[backups] automatic run", flush=True)
                    run_backups()
            except Exception as e:
                print(f"[backups] {e}", flush=True)
            time.sleep(60)


_backup_scheduler = BackupScheduler()


def _backup_summary():
    s = load_settings()
    st = _backups.state()
    run = st.get("_run", {})
    devices = []
    for d in ios_devices(s, off=True):
        vers = _backups.versions(d["id"])
        sess = hub.sessions.get(d["id"])
        devices.append({
            "id": d["id"], "name": d.get("name"), "off": bool(d.get("off")),
            "hostname": sess.hostname if sess else None,
            "versions": len(vers), "latest": vers[-1] if vers else None,
            "changed_last_run": d["id"] in run.get("changed", []),
            **{k: st.get(d["id"], {}).get(k) for k in
               ("last_attempt", "last_ok", "last_change", "error")}})
    return {"settings": s["backups"], "running": _backup_lock.locked(),
            "last_run": run.get("t"), "next_run": BackupScheduler.next_due(s),
            "devices": devices}


@app.route("/api/backups")
def api_backups():
    return jsonify(_backup_summary())


@app.route("/api/backups/run", methods=["POST"])
def api_backups_run():
    ids = (request.json or {}).get("devices") or None
    known = {d["id"] for d in ios_devices(off=True)}
    if ids and not set(ids) <= known:
        return api_error("unknown device", 400)
    results = run_backups(ids)
    if results is None:
        return api_error("a backup is already running", 409)
    return jsonify({"results": results, **_backup_summary()})


@app.route("/api/backups/<dev>/versions")
def api_backup_versions(dev):
    hub.device_conf(dev)                               # validates the id
    return jsonify({"device": dev, "versions": _backups.versions(dev)})


@app.route("/api/backups/<dev>/diff")
def api_backup_diff(dev):
    hub.device_conf(dev)
    vers = [v["id"] for v in _backups.versions(dev)]
    if len(vers) < 1:
        return api_error("no backups of this device yet", 404)
    b = request.values.get("to") or vers[-1]
    if b not in vers:
        return api_error("unknown version", 404)
    older = [v for v in vers if v < b]
    a = request.values.get("from") or (older[-1] if older else b)
    if a not in vers:
        return api_error("unknown version", 404)
    return jsonify(_backups.diff(dev, a, b))


@app.route("/api/backups/<dev>/<vid>")
def api_backup_version(dev, vid):
    hub.device_conf(dev)
    try:
        text = _backups.read(dev, vid)
    except (OSError, ValueError):
        return api_error("unknown version", 404)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", hub.device_conf(dev).get("name") or dev)
    return Response(text, mimetype="text/plain",
                    headers={"Content-Disposition": f'inline; filename="{name}_{vid}.cfg"'})


@app.route("/api/backups.zip")
def api_backups_zip():
    s = load_settings()
    names = {}
    for d in ios_devices(s, off=True):
        sess = hub.sessions.get(d["id"])
        names[d["id"]] = (sess.hostname if sess and sess.hostname else None) or d.get("name") or d["id"]
    data = _backups.zip(names, all_versions=request.values.get("all") == "1")
    stamp = time.strftime("%Y%m%d-%H%M")
    kind = "all-versions" if request.values.get("all") == "1" else "latest"
    return Response(data, mimetype="application/zip", headers={
        "Content-Disposition": f'attachment; filename="retro-sdwan-configs-{kind}-{stamp}.zip"'})


# ---------------- settings ----------------

# Passwords never go back to the browser: they come out as this placeholder,
# and a placeholder coming back in means "keep what's stored".
_SECRET_MASK = "•" * 8
_DEVICE_SECRETS = ("login_password", "enable_password", "snmp_community")
_NMC_SECRETS = ("community", "write_community")


def _masked(s):
    s = json.loads(json.dumps(s))
    for d in s.get("devices", []):
        for box, fields in ((d, _DEVICE_SECRETS), (d.get("nmc") or {}, _NMC_SECRETS)):
            for f in fields:
                if box.get(f):
                    box[f] = _SECRET_MASK
    for part in ("unifi", "sip_trunk"):
        if isinstance(s.get(part), dict):
            s[part].pop("password", None)
    return s


def _unmask_devices(items, stored):
    old = {x.get("id"): x for x in stored}
    for d in items:
        was = old.get(d.get("id"), {})
        for box, prev, fields in ((d, was, _DEVICE_SECRETS),
                                  (d.get("nmc") or {}, was.get("nmc") or {}, _NMC_SECRETS)):
            for f in fields:
                if box.get(f) == _SECRET_MASK:
                    box[f] = prev.get(f, "")
    return items


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        s = load_settings()
        body = request.json or {}
        for k, v in body.items():
            if k == "devices":
                if (not isinstance(v, list) or not v
                        or not all(d.get("id") for d in v)):
                    return api_error("devices must be a non-empty list with ids", 400)
                ids = [d["id"] for d in v]
                if len(ids) != len(set(ids)):
                    return api_error("duplicate device ids", 400)
                unseen = [d.get("name") or d["id"] for d in s["devices"]
                          if "known" in body and d["id"] not in body["known"]]
                if unseen:
                    return api_error("another browser added " + ", ".join(unseen) +
                                     " meanwhile; reload the page, then make your change", 409)
                before = {d["id"]: json.dumps(d, sort_keys=True) for d in s["devices"]}
                s["devices"] = _unmask_devices(v, s["devices"])
                after = {d["id"]: json.dumps(d, sort_keys=True) for d in s["devices"]}
                # hang up on devices that were removed or changed
                stale = [i for i in before if before[i] != after.get(i)]
            elif k == "port_shut":
                old = s[k]
                new = switchmod.shut_message(v.get("message", old["message"]))
                known = [m for m in [old["message"], *old["earlier"]] if m and m != new]
                s[k] = {"message": new, "keep_old": bool(v.get("keep_old", old["keep_old"])), "earlier": list(dict.fromkeys(known))[:10]}
            elif k == "https":
                continue    # only /api/account/webapp
            elif k in DEFAULT_SETTINGS:
                if isinstance(v, dict) and isinstance(s.get(k), dict):
                    s[k].update(v)
                else:
                    s[k] = v
        save_settings(s)
        if "devices" in body:
            for i in stale:
                hub.forget_device(i)
                with _tc_watch_lock:
                    if w := _tc_watches.pop(i, None):
                        w[1].seen = 0            # stops reading modems
        _autopoll.configure(s)
        return jsonify({"ok": True, "settings": _masked(s)})
    return jsonify(_masked(load_settings()))


# ---------------- home and show server ----------------

# what each of the two keeps for itself: its own address and web page
_OWN_SETTINGS = ("app_host", "listen", "https")


def _shared_settings():
    return {k: v for k, v in load_settings().items() if k not in _OWN_SETTINGS}


def _keep_shared(d):
    mine = load_settings()
    save_settings({**{k: v for k, v in d.items() if k not in _OWN_SETTINGS}, **{k: mine[k] for k in _OWN_SETTINGS if k in mine}})


def _twin_changed(name, before, after):
    """A document was replaced by the other server's: drop what is known from the old one."""
    if name == "lines":
        _lines.reload()
    elif name == "config":
        old, new = ({d["id"]: d for d in c.get("devices", [])} for c in (before, after))
        for i in old:
            if old[i] != new.get(i):
                hub.forget_device(i)
        _autopoll.configure(load_settings())


def _twin_docs():
    D, path = twinmod.Doc, lambda n: os.path.join(DATA_DIR, n + ".json")
    return {"config": D(CONFIG_PATH, {}, load=_shared_settings, save=_keep_shared),
            "users": D(path("users"), {"users": {}}, lock=_users._lock, mode=0o600),
            "radius": D(path("radius"), {}, lock=_radius_store.lock, mode=0o600),
            "showmap": D(path("showmap"), {"maps": []}, lock=_showmaps.lock),
            "phonebook": D(path("phonebook"), {"books": []}, lock=_phonebooks.lock),
            "directory": D(DIRECTORY_PATH, []),
            # found by looking at the gear: home's version stands, there is nothing to decide
            "netmap": D(NETMAP_PATH, {}, lock=_netmap_file_lock, oneway=True),
            "lines": D(path("lines"), {}, lock=_lines.lock, oneway=True),
            "callaudit": D(AUDIT_PATH, {}, oneway=True)}


_twin = twinmod.Twin(DATA_DIR, _twin_docs(), twinmod.Media(MEDIA_DIR), changed=_twin_changed, standby=hub.let_go,
                     names=lambda: {d["id"]: d.get("name") or d["id"] for d in load_settings()["devices"]})


@app.route(twinmod.PATH, methods=["POST"])
def api_twin_sync():
    """The show server asks. Not signed in: its question is sealed with the shared key."""
    try:
        return Response(_twin.answer(request.get_data(), request.remote_addr), mimetype="application/octet-stream")
    except (PermissionError, KeyError, ValueError):
        return api_error("not the show server", 403)


@app.route("/api/twin", methods=["GET", "POST"])
def api_twin():
    if request.method == "POST":
        if (no := _need_admin()):
            return no
        b = request.json or {}
        _twin.setup(b.get("role") or "", b.get("peer"), b.get("key"))
    st = _twin.status()
    st["admin"] = bool((g.user or {}).get("admin"))
    if st["admin"] and request.values.get("key"):
        st["key"] = _twin.conf()["key"]
    return jsonify(st)


@app.route("/api/twin/decide", methods=["POST"])
def api_twin_decide():
    """{take: [ids], leave: [ids]}: what was changed at the show"""
    if (no := _need_admin()):
        return no
    b = request.json or {}
    wrong = _twin.decide(b.get("take") or [], b.get("leave") or [])
    return jsonify({**_twin.status(), "admin": True, "wrong": wrong})


# ---------------- CDR autopoller ----------------

class AutoPoller:
    def __init__(self):
        self.enabled = False
        self.interval = 60
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def configure(self, settings):
        ap = settings.get("cdr_autopoll", {})
        self.enabled = bool(ap.get("enabled"))
        self.interval = max(15, int(ap.get("interval_sec", 60)))
        self._wake.set()

    def _loop(self):
        while True:
            self._wake.wait(self.interval if self.enabled else 5)
            self._wake.clear()
            if not self.enabled or _twin.quiet():
                continue
            try:
                if hub.device_conf(hub.default_id("router")).get("off"):
                    continue
                poll_cdr_once()
            except Exception as e:
                print(f"[autopoll] {e}")


_autopoll = AutoPoller()
_autopoll.configure(load_settings())


def _ssl_context(s):
    if not s.get("https", {}).get("enabled"):
        return None
    cert = os.path.join(DATA_DIR, "webapp-cert.pem")
    key = os.path.join(DATA_DIR, "webapp-key.pem")
    if not (os.path.exists(cert) and os.path.exists(key)):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", key, "-out", cert, "-days", "3650",
             "-subj", "/CN=retro-sdwan"],
            check=True, capture_output=True)
        print("generated self-signed certificate in data/")
    return (cert, key)


def _first_connect():
    try:
        rid = next((d["id"] for d in ios_devices() if d.get("role") == "router"), None)
        if rid and not _twin.quiet():
            print(f"Router connected: {hub.session(rid).connect()}", flush=True)
    except Exception as e:
        print(f"Router not connected yet: {e}", flush=True)


if __name__ == "__main__":
    s = load_settings()
    host = s["listen"]["host"]
    port = int(s["listen"]["port"])
    ctx = _ssl_context(s)
    scheme = "https" if ctx else "http"
    print(f"Retro SD-WAN listening on {scheme}://{host}:{port}")
    # in the background: an unreachable router mustn't hold up the web page
    threading.Thread(target=_first_connect, daemon=True).start()
    _autopoll.start()
    _collector.start()
    _backup_scheduler.start()
    _line_watcher.start()
    _pbx.clock.start()
    _twin.start()
    if _radius_store.read()["enabled"]:
        _radius.start()
        print("RADIUS server: " + (_radius.error or "on"), flush=True)
    if s["syslog"]["enabled"]:
        _syslog.start()
        print("log server: " + (_syslog.error or f"on, port {_syslog.port}"), flush=True)
    app.run(host=host, port=port, threaded=True, ssl_context=ctx)
