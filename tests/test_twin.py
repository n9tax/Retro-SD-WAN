"""The home and the show server: what is copied, what is offered, who is in charge."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, __file__.rsplit("/", 2)[0])
from router import twin as T
from router.generate import ValidationError

# ---------- differences ----------
A = {"devices": [{"id": "a", "name": "one", "login_password": "pw1"}, {"id": "b", "name": "two"}],
     "call_audit": {"circuits": [{"num": 101, "a": {"place": "dev:a", "port": "0/1/0"}}], "codes": {}}, "n": 1, "x": [1, 2]}
B = json.loads(json.dumps(A))
B["devices"][0]["login_password"] = "pw2"
B["devices"].pop(1)
B["call_audit"]["circuits"].append({"num": 102, "type": "HDSL", "a": {"place": "dev:a", "port": "0/2/0"}, "z": {"place": "dev:b", "port": "1/0"}})
B["x"] = [2]
del B["n"]
assert T.patch(A, T.diff(A, B)) == (B, []) and T.patch(B, T.diff(B, A))[0]["n"] == 1 and not T.diff(A, A)
its = {json.dumps(i["at"]): i for i in T.items("config", A, B)}
assert len(its) == 5
say = [T.words(i, A, {"a": "GW-A", "b": "GW-B"}) for i in its.values()]
assert {"title": "HDSL circuit 102: GW-A 0/2/0 to GW-B 1/0", "kind": "new", "lines": ["type: HDSL"]} in say
assert "pw1" not in json.dumps(say) and "pw2" not in json.dumps(say)
assert any(w["title"] == "Device: two" and w["kind"] == "removed" for w in say)
# bookkeeping isn't a change; a list without anything to tell its records apart is one value
assert not T.diff({"m": [{"id": 1, "rev": 1, "saved": 5}]}, {"m": [{"id": 1, "rev": 9, "saved": 7}]})
assert T.diff([{"q": 1}], [{"q": 2}]) == [["set", [], [{"q": 2}]]]
assert T.diff([], [{"number": "1"}]) == [["set", [["number", "1"]], {"number": "1"}]]
# a change to something home deleted has no place any more
assert T.patch({"m": []}, [["set", ["m", ["id", 1], "name"], "x"]]) == ({"m": []}, [["set", ["m", ["id", 1], "name"], "x"]])

# ---------- the seal ----------
K = T.new_key()
box = T._seal(K, {"secret": "word" * 50}, "show")
assert T._open(K, box, "show") == {"secret": "word" * 50} and b"word" not in box
for key, raw, side in ((T.new_key(), box, "show"), (K, box, "home"), (K, box[:-1] + bytes([box[-1] ^ 1]), "show"), (K, b"", "show")):
    try:
        T._open(key, raw, side)
        raise SystemExit("opened a box it shouldn't")
    except PermissionError:
        pass
print("differences and seal OK")


# ---------- two servers, over real HTTP ----------
class Side:
    def __init__(self, root, name):
        self.dir = os.path.join(root, name)
        self.data, self.mediadir = os.path.join(self.dir, "data"), os.path.join(self.dir, "media")
        os.makedirs(self.data), os.makedirs(self.mediadir)
        self.told = []
        D = lambda n, **k: T.Doc(os.path.join(self.data, n + ".json"), {}, **k)
        self.media = T.Media(self.mediadir)
        self.t = T.Twin(self.data, {"config": D("config"), "showmap": D("showmap"), "lines": D("lines", oneway=True)},
                        self.media, changed=lambda n, a, b: self.told.append(n),
                        standby=lambda: self.told.append("standby"), names=lambda: {"a": "GW-A"})

    def put(self, n, d):
        self.t.docs[n].write(d)

    def get(self, n):
        return self.t.docs[n].read()

    def file(self, n, data):
        os.makedirs(os.path.dirname(os.path.join(self.mediadir, n)), exist_ok=True)
        with open(os.path.join(self.mediadir, n), "wb") as f:
            f.write(data)


root = tempfile.TemporaryDirectory()
home, show = Side(root.name, "home"), Side(root.name, "show")
UP = [True]


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        try:
            if not UP[0]:
                raise PermissionError
            out, code = home.t.answer(raw), 200
        except PermissionError:
            out, code = b"no", 403 if UP[0] else 502
        self.send_response(code)
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
home.t.setup("home")
key = home.t.conf()["key"]
assert len(key) == 48 and oct(os.stat(home.t.conf_path).st_mode)[-3:] == "600"
for bad in (("show", "", key), ("show", "x:1", "short"), ("boss",)):
    try:
        show.t.setup(*bad)
        raise SystemExit("took a bad setup")
    except ValidationError:
        pass
assert not show.t.quiet()
show.t.setup("show", f"127.0.0.1:{srv.server_port}", key)
assert show.t.quiet() and not home.t.quiet()


def rnd():
    show.t.round()
    assert show.t.error is None, show.t.error


# the first copy: home's version, whatever the show server had
home.put("config", A)
home.put("showmap", {"maps": [{"id": "m1", "rev": 3, "saved": 1, "name": "Floor", "tables": [{"id": "t1", "x": 1}, {"id": "t2", "x": 2}]}]})
home.put("lines", {"a": 1})
home.file("en/one.au", b"one")
home.file("music.au", b"m" * 100000)
show.put("config", {"left": "over"})
show.file("old.au", b"old")
rnd()
assert show.get("config") == A and show.get("showmap") == home.get("showmap") and show.get("lines") == {"a": 1}
assert show.media.read() == home.media.read() and not home.t.status()["items"]
assert set(show.told) == {"config", "showmap", "lines"}
show.told.clear()
rnd()
assert not show.told                                # nothing new, nothing written

# home changes, show follows; also a deletion
c = home.get("config")
c["devices"][1]["name"] = "TWO"
home.put("config", c)
os.remove(os.path.join(home.mediadir, "music.au"))
rnd()
assert show.get("config") == c and "music.au" not in show.media.read() and not home.t.status()["waiting"]

# home goes away: not at once, but then
UP[0] = False
show.t.round()
assert show.t.error and show.t.quiet()
show.t.last_ok -= T.AWAY + 1
show.t.round()
assert show.t.active and not show.t.quiet() and show.t.status()["active"]
assert "standby" not in show.told
again = T.Twin(show.data, show.t.docs, show.media)      # a restart at the show changes nothing
assert again.active

# at the show: a new circuit, a renamed device, a moved table, a new sound, new marks
s = show.get("config")
s["call_audit"]["circuits"].append({"num": 110, "type": "T1", "a": {"place": "dev:a", "port": "0/3/0"}})
s["devices"][0]["name"] = "renamed"
show.put("config", s)
m = show.get("showmap")
m["maps"][0]["tables"][0]["x"] = 77
m["maps"][0]["rev"] = 4
show.put("showmap", m)
show.file("show.au", b"rick" * 1000)
show.put("lines", {"a": 2})
# at home meanwhile: another field of the same device, another table
c = home.get("config")
c["devices"][0]["login_password"] = "newer"
home.put("config", c)
h = home.get("showmap")
h["maps"][0]["tables"][1]["x"] = 88
home.put("showmap", h)

# back again
UP[0] = True
rnd()
assert show.t.quiet() and show.told.count("standby") == 1
assert home.t.partner() is None and show.t.partner() == "127.0.0.1"
st = home.t.status()
assert st["there"] and st["waiting"] == 4 and show.t.waiting == 4
by = {i["title"]: i for i in st["items"]}
assert set(by) == {"T1 circuit 110: GW-A 0/3/0 to nowhere", "Device: renamed", "Show map: Floor", "Audio or picture: show.au"}, by
assert by["Device: renamed"]["lines"] == ["name: one → renamed"] and by["Show map: Floor"]["lines"] == ["tables t1 x: 1 → 77"]
assert home.get("config") == c and home.get("showmap") == h           # nothing changed here yet
s = show.get("config")                                                # but the show server has both
assert s["devices"][0] == {"id": "a", "name": "renamed", "login_password": "newer"} and len(s["call_audit"]["circuits"]) == 2
assert [t["x"] for t in show.get("showmap")["maps"][0]["tables"]] == [77, 88] and show.get("lines") == {"a": 1}
rnd()
assert home.t.status()["waiting"] == 4                                # asking again doesn't lose them

# take three, throw one away
ids = {k: v["id"] for k, v in by.items()}
assert home.t.decide(take=[v for k, v in ids.items() if k != "Device: renamed"], leave=[ids["Device: renamed"]]) == []
assert home.t.status()["waiting"] == 0 and home.media.read() == show.media.read()
assert home.get("showmap")["maps"][0]["rev"] == 4 and home.get("showmap")["maps"][0]["tables"][0]["x"] == 77
assert home.get("config")["devices"][0]["name"] == "one" and "config" in home.told
rnd()
assert show.get("config") == home.get("config") and show.get("showmap") == home.get("showmap") and home.t.status()["waiting"] == 0
rnd()
assert not home.t._waiting()["refused"] and not os.listdir(home.t.hold)
# the same change again is a new one, not one that was already refused
s = show.get("config")
s["devices"][0]["name"] = "renamed"
show.put("config", s)
rnd()
assert home.t.status()["waiting"] == 1 and show.t.quiet()             # also when made on standby
# home deletes that device: the change goes with it
c = home.get("config")
c["devices"].pop(0)
home.put("config", c)
rnd()
assert home.t.status()["waiting"] == 0 and show.get("config") == home.get("config")

# somebody else's key, and a file outside the folder
wrong = T._seal(T.new_key(), {"do": "sync", "n": "1"}, "show")
try:
    home.t.answer(wrong)
    raise SystemExit("answered a stranger")
except PermissionError:
    pass
for rel in ("../data/twin.json", "/etc/passwd", ".hidden", "a/../../x"):
    try:
        home.media.place(rel)
        raise SystemExit("left the folder")
    except ValidationError:
        pass
# stopped halfway: home's news must not come back as changes made at the show
c = home.get("config")
c["devices"][0]["name"] = "first news"
home.put("config", c)
real, show.t._files = show.t._files, lambda *a: 1 / 0
show.t.round()
assert show.t.error
c["devices"][0]["name"] = "second news"
home.put("config", c)
show.t._files = real
rnd()
assert show.get("config") == c and home.t.status()["waiting"] == 0
srv.shutdown()
print("two servers OK")

# ---------- the app itself ----------
import sandbox  # noqa: E402
import app as A2  # noqa: E402
A2.app.testing = True
web = A2.app.test_client()
assert web.post(T.PATH, data=b"x" * 80).status_code == 403
assert web.get("/api/twin").json["role"] == "" and web.post("/api/twin", json={"role": "home"}).status_code == 403
A2._users.add("boss", "password1", admin=True)
assert web.get("/api/twin").status_code == 401 and web.post("/api/twin/decide", json={}).status_code == 401
A2._twin.setup("home")
A2._twin.media.folder = tempfile.mkdtemp()
q = A2._twin.conf()["key"]
r = web.post(T.PATH, data=T._seal(q, {"do": "sync", "n": "7", "active": False}, "show"))
a = T._open(q, r.data, "home")
assert A2._twin.partner() == "127.0.0.1"
assert r.status_code == 200 and a["n"] == "7" and set(a["docs"]) == {*A2._twin.docs, "media"}
assert not set(A2._OWN_SETTINGS) & set(a["docs"]["config"])
# the other's settings come in, this server's own address stays
s = A2.load_settings()
A2.save_settings({**s, "app_host": "192.0.2.9"})
A2._keep_shared({**a["docs"]["config"], "app_host": "192.0.2.1", "billing": {"rate_per_minute": 9}})
assert A2.load_settings()["app_host"] == "192.0.2.9" and A2.load_settings()["billing"]["rate_per_minute"] == 9
# on standby nothing asks the gear by itself
A2._twin.setup("show", "192.0.2.1:8080", q)
assert A2._twin.quiet() and A2.BackupScheduler.next_due() is None
A2._twin.active = True
assert A2.BackupScheduler.next_due() is not None


class Sess:
    closed, bye = False, 0

    def hang_up(self):
        self.bye += 1

    disconnect = hang_up


x = A2.hub.sessions["gw"] = Sess()
A2.hub.let_go()
time.sleep(.2)
assert x.closed and x.bye == 1 and not A2.hub.sessions and not A2.hub.closing
print("app OK")
