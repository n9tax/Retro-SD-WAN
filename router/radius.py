"""A small RADIUS server (RFC 2865, 2866, 2869), so one list of people opens the
dial-in modems and the routers.

Two kinds of user, and never one for the other:
  dialup      gets a PPP session on a dial-in chassis. The password is kept
              readable, because CHAP can't work with a hash.
  maintainer  signs in to routers and switches. Only a hash is kept.

data/radius.json holds users and clients (the gear allowed to ask, each with its
shared secret); data/radius.sqlite who signed in and the call records."""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import struct
import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

from router.auth import LoginLimiter
from router.generate import ValidationError
from router.users import temp_password

AUTH_PORTS, ACCT_PORTS = (1812, 1645), (1813, 1646)      # today's and yesterday's
ACCESS_REQUEST, ACCESS_ACCEPT, ACCESS_REJECT, ACCT_REQUEST, ACCT_RESPONSE = 1, 2, 3, 4, 5
KINDS = ("dialup", "maintainer")
CLIENT_KINDS = {"dialin": "dialup", "gear": "maintainer"}   # who may sign in through it
USR, CISCO = 429, 9
KEEP_DAYS = 365

A = {"User-Name": 1, "User-Password": 2, "CHAP-Password": 3, "NAS-IP-Address": 4, "NAS-Port": 5,
     "Service-Type": 6, "Framed-Protocol": 7, "Framed-IP-Address": 8, "Framed-IP-Netmask": 9,
     "Reply-Message": 18, "Session-Timeout": 27, "Idle-Timeout": 28, "Called-Station-Id": 30,
     "Calling-Station-Id": 31, "Acct-Status-Type": 40, "Acct-Input-Octets": 42, "Acct-Output-Octets": 43,
     "Acct-Session-Id": 44, "Acct-Session-Time": 46, "Acct-Terminate-Cause": 49, "CHAP-Challenge": 60,
     "NAS-Port-Type": 61, "EAP-Message": 79, "Message-Authenticator": 80}
TERMINATE = {1: "hung up by the caller", 2: "line lost", 3: "service lost", 4: "idle too long", 5: "time was up",
             6: "ended by an admin", 7: "admin reboot", 8: "port error", 9: "NAS error", 10: "NAS request",
             11: "NAS reboot", 15: "service unavailable", 16: "callback", 17: "user error", 18: "host request"}

_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
_SECRET = re.compile(r"[A-Za-z0-9._-]{8,15}")               # the HiPer ARC takes 15


class Bad(Exception):
    """A packet to ignore, with the reason for the log."""


# ---------- packets ----------

def parse(data):
    """-> (code, id, authenticator, [(type, value)])"""
    if len(data) < 20:
        raise Bad("too short")
    code, ident, length = struct.unpack("!BBH", data[:4])
    if not 20 <= length <= len(data):
        raise Bad("wrong length")
    attrs, i = [], 20
    while i < length:
        if i + 2 > length or data[i + 1] < 2 or i + data[i + 1] > length:
            raise Bad("damaged attribute")
        attrs.append((data[i], data[i + 2:i + data[i + 1]]))
        i += data[i + 1]
    return code, ident, data[4:20], attrs


def attr(kind, value):
    if isinstance(value, int):
        value = struct.pack("!I", value)
    elif isinstance(value, str):
        value = value.encode()
    return bytes([A.get(kind, kind), len(value) + 2]) + value


def cisco_pair(text):
    v = text.encode()
    return attr(26, struct.pack("!IBB", CISCO, 1, len(v) + 2) + v)


def build(code, ident, request_auth, body, secret, sign=False):
    """A reply; sign adds a Message-Authenticator (only for who sent one)."""
    if sign:
        body = attr(80, bytes(16)) + body                   # first, as advised since 2024
    head = struct.pack("!BBH", code, ident, 20 + len(body))
    if sign:
        mac = hmac.new(secret, head + request_auth + body, hashlib.md5).digest()
        body = attr(80, mac) + body[18:]
    return head + hashlib.md5(head + request_auth + body + secret).digest() + body


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def unhide(value, secret, request_auth):
    """User-Password (PAP) as it was typed."""
    if not value or len(value) % 16 or len(value) > 128:
        raise Bad("damaged password")
    out, last = b"", request_auth
    for i in range(0, len(value), 16):
        out += _xor(value[i:i + 16], hashlib.md5(secret + last).digest())
        last = value[i:i + 16]
    return out.rstrip(b"\0")


def hide(password, secret, request_auth):
    password += bytes(-len(password) % 16 or (0 if password else 16))
    out, last = b"", request_auth
    for i in range(0, len(password), 16):
        last = _xor(password[i:i + 16], hashlib.md5(secret + last).digest())
        out += last
    return out


def signature_ok(data, secret):
    """Message-Authenticator of an Access-Request, True when there is none."""
    i, length = 20, struct.unpack("!H", data[2:4])[0]
    while i < length:
        if data[i] == 80:
            blank = data[:i + 2] + bytes(16) + data[i + 18:length]
            return data[i + 1] == 18 and hmac.compare_digest(
                hmac.new(secret, blank, hashlib.md5).digest(), data[i + 2:i + 18])
        i += data[i + 1]
    return True


# ---------- users and clients ----------

class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()

    def read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except FileNotFoundError:
            d = {}
        return {"enabled": False, "users": {}, "clients": {}, **d}

    def _write(self, d):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, self.path)

    def enable(self, on):
        with self.lock:
            self._write({**self.read(), "enabled": bool(on)})

    # -- users --

    def users(self):
        """Everyone, without passwords or hashes."""
        return [{"name": n, **{k: v for k, v in u.items() if k not in ("password", "hash")}}
                for n, u in sorted(self.read()["users"].items())]

    def password(self, name):
        """A dial-up user's, to read out again."""
        return self.read()["users"].get(name, {}).get("password")

    def set_user(self, name, new=False, **ch):
        """Add or change. Returns the password if it was set here. Fields: kind, password
        (empty = made up), level (maintainer: 1-15), ip, idle, session (dialup), expires, disabled, note."""
        name = str(name or "").strip().lower()
        if not _NAME.fullmatch(name):
            raise ValidationError("a user name is letters, digits, dot, dash or underscore, up to 32")
        with self.lock:
            d = self.read()
            old = d["users"].get(name)
            if new and old:
                raise ValidationError(f"there already is a user {name!r}")
            if not new and not old:
                raise ValidationError(f"no user {name!r}")
            u = dict(old or {"kind": ch.get("kind"), "created": int(time.time())})
            if u["kind"] not in KINDS:
                raise ValidationError("a user is dialup or maintainer")
            told = None
            if new or "password" in ch:
                told = str(ch.get("password") or "") or temp_password()
                least = 4 if u["kind"] == "dialup" else 8
                if not least <= len(told) <= 64 or not told.isascii() or not told.isprintable():
                    raise ValidationError(f"the password needs {least} to 64 plain characters")
                if u["kind"] == "dialup":
                    u["password"] = told
                else:
                    if told.lower() == name:
                        raise ValidationError("the password can't be the user name")
                    u["hash"] = generate_password_hash(told)
            for k, top in (("level", 15), ("idle", 86400), ("session", 86400 * 7)):
                if k in ch:
                    v = int(ch[k] or 0) if str(ch[k] or 0).isdigit() else -1
                    if not 0 <= v <= top:
                        raise ValidationError(f"{k}: 0 to {top}")
                    u[k] = v
            if u["kind"] == "maintainer":
                u["level"] = u.get("level") or 15
            if ch.get("ip"):
                try:
                    u["ip"] = str(ipaddress.IPv4Address(str(ch["ip"]).strip()))
                except ValueError:
                    raise ValidationError("the fixed address isn't an IPv4 address")
            elif "ip" in ch:
                u.pop("ip", None)
            if "expires" in ch:
                u["expires"] = int(ch["expires"] or 0)
            if "disabled" in ch:
                u["disabled"] = bool(ch["disabled"])
            if "note" in ch:
                u["note"] = str(ch["note"] or "")[:80]
            d["users"][name] = u
            self._write(d)
        return told

    def remove_user(self, name):
        with self.lock:
            d = self.read()
            if not d["users"].pop(name, None):
                raise ValidationError(f"no user {name!r}")
            self._write(d)

    # -- clients --

    def clients(self):
        return [{"address": a, "name": c["name"], "kind": c["kind"]} for a, c in sorted(self.read()["clients"].items())]

    def set_client(self, address, name, kind, secret=None):
        """Returns its secret; a made-up one if none is given, the old one if it has one."""
        try:
            address = str(ipaddress.ip_network(str(address).strip())).removesuffix("/32")
        except ValueError:
            raise ValidationError("a client is an IP address or a network such as 192.0.2.0/24")
        if kind not in CLIENT_KINDS:
            raise ValidationError("a client is dialin or gear")
        if secret and not _SECRET.fullmatch(secret):
            raise ValidationError("the shared secret needs 8 to 15 letters, digits, dots or dashes")
        with self.lock:
            d = self.read()
            old = d["clients"].get(address, {})
            secret = secret or old.get("secret") or secrets.token_hex(7)
            d["clients"][address] = {"name": str(name or address)[:40], "kind": kind, "secret": secret}
            self._write(d)
        return secret

    def remove_client(self, address):
        with self.lock:
            d = self.read()
            if not d["clients"].pop(address, None):
                raise ValidationError(f"no client {address}")
            self._write(d)

    def client_of(self, ip, clients=None):
        ip = ipaddress.ip_address(ip)
        hits = [(ipaddress.ip_network(a), c) for a, c in (clients or self.read()["clients"]).items()]
        hits = [(n.prefixlen, c) for n, c in hits if ip in n]
        return max(hits, key=lambda h: h[0])[1] if hits else None


# ---------- what happened ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS logins (t INTEGER, user TEXT, client TEXT, ok INTEGER, reason TEXT, caller TEXT, port INTEGER);
CREATE INDEX IF NOT EXISTS logins_t ON logins (t);
CREATE TABLE IF NOT EXISTS sessions (client TEXT, id TEXT, user TEXT, start INTEGER, stop INTEGER, seen INTEGER,
  secs INTEGER, bytes_in INTEGER, bytes_out INTEGER, ip TEXT, caller TEXT, called TEXT, cause TEXT,
  PRIMARY KEY (client, id, user));
"""


class Log:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()
        old = int(time.time()) - KEEP_DAYS * 86400
        with self.lock, self.db:
            self.db.execute("DELETE FROM logins WHERE t < ?", (old,))
            self.db.execute("DELETE FROM sessions WHERE seen < ?", (old,))

    def login(self, user, client, ok, reason="", caller="", port=None):
        with self.lock, self.db:
            self.db.execute("INSERT INTO logins VALUES (?,?,?,?,?,?,?)",
                            (int(time.time()), user, client, int(ok), reason, caller, port))

    def accounting(self, client, status, v):
        """status 1 start, 2 stop, 3 still up, 7/8 the NAS came up or goes down."""
        now = int(time.time()) - min(v.get("delay") or 0, 86400)
        with self.lock, self.db:
            if status in (7, 8):
                self.db.execute("UPDATE sessions SET stop=?, cause='NAS restarted' WHERE client=? AND stop IS NULL", (now, client))
                return
            self.db.execute("""INSERT INTO sessions (client, id, user, start, seen, ip, caller, called) VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT (client, id, user) DO UPDATE SET seen=excluded.seen, ip=coalesce(excluded.ip, ip),
                caller=coalesce(excluded.caller, caller), called=coalesce(excluded.called, called)""",
                            (client, v["id"], v["user"], now - (v.get("secs") or 0), now, v.get("ip"), v.get("caller"), v.get("called")))
            if status in (2, 3):
                self.db.execute("UPDATE sessions SET secs=?, bytes_in=?, bytes_out=?, stop=?, cause=? WHERE client=? AND id=? AND user=?",
                                (v.get("secs"), v.get("bytes_in"), v.get("bytes_out"), now if status == 2 else None,
                                 v.get("cause"), client, v["id"], v["user"]))

    def _rows(self, sql, *args):
        with self.lock:
            cur = self.db.execute(sql, args)
            names = [c[0] for c in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def recent(self, n=50):
        return {"logins": self._rows("SELECT * FROM logins ORDER BY t DESC, rowid DESC LIMIT ?", n),
                "sessions": self._rows("SELECT * FROM sessions ORDER BY stop IS NOT NULL, seen DESC LIMIT ?", n)}

    def last_login(self):
        return {r["user"]: r["t"] for r in self._rows("SELECT user, max(t) t FROM logins WHERE ok=1 GROUP BY user")}


# ---------- the server ----------

class Server:
    def __init__(self, store, log, own_logins=lambda ip: [], ports=(AUTH_PORTS, ACCT_PORTS), host="0.0.0.0"):
        """own_logins(ip): [(user, password)] this app itself signs in to that router with; they
        must keep working once the router asks RADIUS instead of its own list."""
        self.store, self.log, self.own_logins = store, log, own_logins
        self.ports, self.host = ports, host
        self.limiter = LoginLimiter(max_failures=10, window_sec=120)
        self.socks, self.threads, self.error, self.ignored = [], [], None, {}
        self.sent = {}                                      # a repeated question gets the same answer
        self.lock = threading.Lock()

    @property
    def running(self):
        return bool(self.socks)

    def start(self):
        with self.lock:
            if self.socks:
                return
            self.error, socks, self.threads = None, [], []
            try:
                for ports, handler in zip(self.ports, (self.access, self.account)):
                    for p in ports:
                        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        socks.append(s)
                        s.bind((self.host, p))
                        s.settimeout(0.5)
                        self.threads.append(threading.Thread(target=self._loop, args=(s, handler), daemon=True))
            except OSError as e:
                self.error = f"port {p}: {e.strerror}"
                for s in socks:
                    s.close()
                return
            self.socks = socks
            for t in self.threads:
                t.start()

    def stop(self):
        with self.lock:
            socks, self.socks = self.socks, []
            for s in socks:
                s.close()
            for t in self.threads if socks else ():      # the ports are free once the readers let go
                t.join(2)

    def _loop(self, sock, handler):
        while sock.fileno() != -1:
            try:
                data, addr = sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                reply = self.answer(data, addr, handler)
                if reply:
                    sock.sendto(reply, addr)
            except Bad as e:
                self._ignore(addr[0], str(e))
            except OSError:
                return
            except Exception as e:                          # one odd packet must not end the service
                self._ignore(addr[0], f"error: {e!r}")

    def _ignore(self, ip, why):
        """RADIUS gives such askers no answer, so show it to whoever wonders."""
        if ip not in self.ignored:
            print(f"[radius] ignored a request from {ip}: {why}", flush=True)
        if len(self.ignored) < 100 or ip in self.ignored:
            self.ignored[ip] = {"why": why, "t": int(time.time())}

    def answer(self, data, addr, handler):
        client = self.store.client_of(addr[0])
        if not client:
            raise Bad("not a known client")
        code, ident, auth, attrs = parse(data)
        key, now = (addr, ident, auth), time.time()
        self.sent = {k: v for k, v in self.sent.items() if now - v[0] < 15}
        if key in self.sent:
            return self.sent[key][1]
        reply = handler(client, addr[0], data, code, ident, auth, attrs)
        self.sent[key] = (now, reply)
        self.ignored.pop(addr[0], None)
        return reply

    # -- sign-ins --

    def access(self, client, ip, data, code, ident, auth, attrs):
        if code != ACCESS_REQUEST:
            raise Bad(f"code {code} on the sign-in port")
        secret = client["secret"].encode()
        if not signature_ok(data, secret):
            raise Bad("wrong shared secret")
        got = {}
        for k, v in attrs:
            got.setdefault(k, v)
        name = got.get(A["User-Name"], b"").decode("utf-8", "replace").strip().lower()
        caller = got.get(A["Calling-Station-Id"], b"").decode("latin1")
        port = int.from_bytes(got.get(A["NAS-Port"], b"\0")[:4], "big")
        user, reason = self._check(client, ip, name, got, auth, secret)
        print(f"[radius] {client['name']}: {name!r} {'signed in' if user else 'refused: ' + reason}", flush=True)
        self.log.login(name, client["name"], bool(user), reason, caller, port)
        body = self._grant(user, got) if user else attr("Reply-Message", "Sign-in refused")
        return build(ACCESS_ACCEPT if user else ACCESS_REJECT, ident, auth, body, secret, sign=A["Message-Authenticator"] in got)

    def _check(self, client, ip, name, got, auth, secret):
        """-> (user or None, reason it was refused)"""
        if self.limiter.blocked((name, ip)):
            return None, "too many wrong passwords, blocked for 2 minutes"
        pap = got.get(A["User-Password"])
        typed = unhide(pap, secret, auth) if pap else None
        if typed is not None and client["kind"] == "gear":
            for user, password in self.own_logins(ip):
                if user.lower() == name and hmac.compare_digest(password.encode(), typed):
                    return {"kind": "maintainer", "level": 15}, ""
        u = self.store.read()["users"].get(name)
        if not u:
            why = "no such user"
        elif u["kind"] != CLIENT_KINDS[client["kind"]]:
            why = f"a {u['kind']} user can't sign in here"
        elif u.get("disabled"):
            why = "switched off"
        elif u.get("expires") and u["expires"] < time.time():
            why = "expired"
        elif typed is not None:
            good = hmac.compare_digest(u["password"].encode(), typed) if u["kind"] == "dialup" \
                else check_password_hash(u["hash"], typed.decode("utf-8", "replace"))
            why = "" if good else "wrong password (or shared secret)"
        elif A["CHAP-Password"] in got:
            v = got[A["CHAP-Password"]]
            want = hashlib.md5(v[:1] + u.get("password", "").encode() + got.get(A["CHAP-Challenge"], auth)).digest()
            why = "CHAP doesn't work for maintainers" if "password" not in u else \
                "" if hmac.compare_digest(want, v[1:]) else "wrong password"
        else:
            why = "neither PAP nor CHAP"
        if why:
            self.limiter.fail((name, ip))
            return None, why
        self.limiter.clear((name, ip))
        return u, ""

    @staticmethod
    def _grant(u, got):
        if u["kind"] == "maintainer":
            return attr("Service-Type", 6 if u["level"] == 15 else 7) + cisco_pair(f"shell:priv-lvl={u['level']}")
        out = attr("Service-Type", 2) + attr("Framed-Protocol", 1)
        # .254 = take one from your own pool
        out += attr("Framed-IP-Address", socket.inet_aton(u.get("ip") or "255.255.255.254"))
        out += attr("Framed-IP-Netmask", socket.inet_aton("255.255.255.255"))
        left = [x for x in (u.get("session"), int(u["expires"] - time.time()) if u.get("expires") else 0) if x]
        if left:
            out += attr("Session-Timeout", max(1, min(left)))
        if u.get("idle"):
            out += attr("Idle-Timeout", u["idle"])
        return out

    # -- call records --

    def account(self, client, ip, data, code, ident, auth, attrs):
        if code != ACCT_REQUEST:
            raise Bad(f"code {code} on the accounting port")
        secret = client["secret"].encode()
        length = struct.unpack("!H", data[2:4])[0]
        if not hmac.compare_digest(hashlib.md5(data[:4] + bytes(16) + data[20:length] + secret).digest(), auth):
            raise Bad("wrong shared secret (call record)")
        got = {}
        for k, v in attrs:
            got.setdefault(k, v)
        num = lambda k: int.from_bytes(got[A.get(k, k)][:4], "big") if A.get(k, k) in got else None      # noqa: E731
        txt = lambda k: got[A[k]].decode("latin1") if A[k] in got else None                              # noqa: E731
        addr = got.get(A["Framed-IP-Address"], b"")
        self.log.accounting(client["name"], num("Acct-Status-Type"), {
            "id": txt("Acct-Session-Id") or "", "user": (txt("User-Name") or "").lower(), "secs": num("Acct-Session-Time"),
            "bytes_in": num("Acct-Input-Octets"), "bytes_out": num("Acct-Output-Octets"), "delay": num(41),
            "ip": socket.inet_ntoa(addr) if len(addr) == 4 and addr not in (b"\0" * 4, b"\xff\xff\xff\xfe") else None,
            "caller": txt("Calling-Station-Id"), "called": txt("Called-Station-Id"),
            "cause": TERMINATE.get(num("Acct-Terminate-Cause"), None)})
        return build(ACCT_RESPONSE, ident, auth, b"", secret)
