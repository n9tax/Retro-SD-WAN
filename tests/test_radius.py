"""The RADIUS server, over real UDP on spare ports."""
import hashlib
import hmac
import os
import socket
import struct
import sys
import tempfile
import time
sys.path.insert(0, __file__.rsplit("/", 2)[0])
from router import radius as r
from router.generate import ValidationError

tmp = tempfile.mkdtemp()
store = r.Store(tmp + "/radius.json")
log = r.Log(tmp + "/radius.sqlite")


def spare():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1], s


(AP, a), (CP, c) = spare(), spare()
a.close(), c.close()
srv = r.Server(store, log, own_logins=lambda ip: [("robot", "robot-pass")], ports=((AP,), (CP,)), host="127.0.0.1")
n = 0


def ask(code, attrs, secret, port, auth=None, sign=False, wait=2.0, sock=None):
    """-> (code, [(type, value)]) or None when nothing comes back."""
    global n
    n = (n + 1) % 256
    auth = auth or os.urandom(16)
    body = b"".join(attrs)
    if sign:
        body += r.attr(80, bytes(16))
    head = struct.pack("!BBH", code, n, 20 + len(body))
    if sign:
        body = body[:-16] + hmac.new(secret, head + auth + body, hashlib.md5).digest()
    if code == r.ACCT_REQUEST:
        auth = hashlib.md5(head + bytes(16) + body + secret).digest()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(wait)
    s.sendto(head + auth + body, ("127.0.0.1", port))
    try:
        d = s.recv(4096)
    except TimeoutError:
        return None
    finally:
        s.close()
    assert d[1] == n and d[4:20] == hashlib.md5(d[:4] + auth + d[20:] + secret).digest(), "reply not signed right"
    code, _, _, at = r.parse(d)
    if sign:
        blank = d[:4] + auth + d[20:22] + bytes(16) + d[38:]
        assert at[0][0] == 80 and at[0][1] == hmac.new(secret, blank, hashlib.md5).digest(), "Message-Authenticator"
    return code, at


def pap(name, password, secret, **kw):
    auth = os.urandom(16)
    return ask(1, [r.attr("User-Name", name), r.attr("User-Password", r.hide(password.encode(), secret, auth))],
               secret, AP, auth=auth, **kw)


def chap(name, password, secret, challenge=None):
    auth, i = os.urandom(16), b"\x07"
    ch = [r.attr("CHAP-Challenge", challenge)] if challenge else []
    return ask(1, [r.attr("User-Name", name), r.attr("CHAP-Password", i + hashlib.md5(i + password.encode() + (challenge or auth)).digest())]
               + ch, secret, AP, auth=auth)


def refused(f, *x, **k):
    try:
        f(*x, **k)
    except ValidationError:
        return True
    return False


assert not store.read()["enabled"] and store.users() == []
secret = store.set_client("127.0.0.0/8", "chassis", "dialin").encode()
assert store.set_client("127.0.0.0/8", "chassis", "dialin").encode() == secret, "a secret stays"
assert oct(os.stat(store.path).st_mode)[-3:] == "600"
made = store.set_user("Guest", new=True, kind="dialup")
assert store.password("guest") == made and "password" not in store.users()[0]
long = "a password longer than sixteen characters"
store.set_user("fixed", new=True, kind="dialup", password=long, ip="192.0.2.7", idle=600, session=3600)
tech = store.set_user("tech", new=True, kind="maintainer", level=15)
store.set_user("look", new=True, kind="maintainer", password="only-looking", level=1)
assert "hash" not in store.users()[2] and tech not in open(store.path).read()
for bad in (dict(name="guest", new=True, kind="dialup"), dict(name="a b", new=True, kind="dialup"), dict(name="x", new=True, kind="boss"),
            dict(name="x", new=True, kind="maintainer", password="short"), dict(name="x", new=True, kind="dialup", ip="1.2.3"), dict(name="nobody", note="x")):
    assert refused(store.set_user, **bad), bad
assert refused(store.set_client, "1.2.3.4", "x", "gear", "bad secret") and refused(store.set_client, "nope", "x", "gear")

srv.start()
assert srv.running and not srv.error
two = r.Server(store, log, ports=((AP,), (CP,)), host="127.0.0.1")
two.start()
assert not two.running and str(AP) in two.error, "a taken port is reported"

code, at = pap("GUEST", made, secret)
got = dict(at)
assert code == 2 and got[6] == struct.pack("!I", 2) and got[8] == b"\xff\xff\xff\xfe"
code, at = pap("fixed", long, secret, sign=True)
got = dict(at)
assert code == 2 and got[8] == socket.inet_aton("192.0.2.7") and got[28] == struct.pack("!I", 600) and got[27] == struct.pack("!I", 3600)
assert chap("guest", made, secret)[0] == 2 and chap("guest", made, secret, os.urandom(20))[0] == 2
assert chap("guest", "wrong", secret)[0] == 3 and pap("guest", "wrong", secret)[0] == 3 and pap("who", "x", secret)[0] == 3
assert pap("tech", tech, secret)[0] == 3, "a maintainer doesn't dial in"
print("dial-up OK")

store.set_client("127.0.0.1", "router", "gear")                      # the closer match wins
gear = store.client_of("127.0.0.1")["secret"].encode()
assert gear != secret and store.client_of("127.9.9.9")["name"] == "chassis" and store.client_of("192.0.2.1") is None
code, at = pap("tech", tech, gear)
assert code == 2 and b"shell:priv-lvl=15" in dict(at)[26] and dict(at)[6] == struct.pack("!I", 6)
code, at = pap("look", "only-looking", gear)
assert code == 2 and b"shell:priv-lvl=1" == dict(at)[26][6:]
assert pap("guest", made, gear)[0] == 3, "a dial-up user must never get into a router"
assert chap("tech", tech, gear)[0] == 3
assert pap("robot", "robot-pass", gear)[0] == 2 and pap("robot", "no", gear)[0] == 3
store.set_user("look", disabled=True)
assert pap("look", "only-looking", gear)[0] == 3
store.set_user("look", disabled=False, expires=int(time.time()) - 5)
assert pap("look", "only-looking", gear)[0] == 3
store.set_user("look", expires=int(time.time()) + 500)
assert pap("look", "only-looking", gear)[0] == 2
for _ in range(10):
    pap("tech", "guess", gear)
assert pap("tech", tech, gear)[0] == 3, "guessing is stopped"
srv.limiter.clear(("tech", "127.0.0.1"))
assert pap("tech", tech, gear)[0] == 2
print("maintainers OK")

assert pap("tech", tech, b"not-the-secret", sign=True, wait=0.4) is None and "secret" in srv.ignored["127.0.0.1"]["why"]
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for junk in (b"", b"\x01", b"\x01\x02\x00\x14", os.urandom(300), struct.pack("!BBH", 1, 1, 24) + bytes(16) + b"\x01\x09ab"):
    s.sendto(junk, ("127.0.0.1", AP))
assert pap("tech", tech, gear)[0] == 2, "rubbish must not stop it"
before = len(log.recent(500)["logins"])
auth = os.urandom(16)
body = r.attr("User-Name", "tech") + r.attr("User-Password", r.hide(tech.encode(), gear, auth))
pkt = struct.pack("!BBH", 1, 9, 20 + len(body)) + auth + body
s.settimeout(2)
s.sendto(pkt, ("127.0.0.1", AP)); one = s.recv(4096)
s.sendto(pkt, ("127.0.0.1", AP))
assert s.recv(4096) == one and len(log.recent(500)["logins"]) == before + 1, "a repeat isn't a second sign-in"
print("rubbish and repeats OK")


def acct(status, sid="00A1", key=gear, **kw):
    at = [r.attr("User-Name", "Guest"), r.attr("Acct-Status-Type", status), r.attr("Acct-Session-Id", sid), r.attr("Calling-Station-Id", "5551000")]
    return ask(4, at + [r.attr(k, v) for k, v in kw.get("more", [])], key, CP, wait=kw.get("wait", 2))


assert acct(1)[0] == 5
x = log.recent()["sessions"][0]
assert x["user"] == "guest" and x["stop"] is None and x["caller"] == "5551000"
assert acct(2, more=[("Acct-Session-Time", 90), ("Acct-Input-Octets", 1000), ("Acct-Output-Octets", 9000), ("Acct-Terminate-Cause", 1),
                     ("Framed-IP-Address", socket.inet_aton("192.0.2.150"))])[0] == 5
x = log.recent()["sessions"][0]
assert (x["secs"], x["bytes_out"], x["ip"], x["cause"]) == (90, 9000, "192.0.2.150", "hung up by the caller") and x["stop"], x
assert acct(1, "00A2")[0] == 5 and acct(7, "x")[0] == 5
assert all(y["stop"] for y in log.recent()["sessions"]), "a restarted NAS has no calls"
assert acct(1, "00A3", key=b"wrong-secret", wait=0.4) is None
print("call records OK")

assert set(log.last_login()) >= {"guest", "tech"}
store.remove_user("guest")
store.remove_client("127.0.0.1")
assert pap("guest", made, secret)[0] == 3
srv.stop()
assert not srv.running and pap("tech", tech, gear, wait=0.3) is None
srv.start()
assert srv.running
srv.stop()
print("ALL PASS")
