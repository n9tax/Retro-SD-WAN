"""The phone system page: what Asterisk is told, that a bad change is undone, and
what a router needs to send calls here."""
import json
import os
import re
import sys
sys.path.insert(0, __file__.rsplit("/", 1)[0])
import sandbox                                      # noqa: E402  before app
from router import callaudit, pbx                   # noqa: E402
from router.generate import ValidationError         # noqa: E402

US = "192.0.2.65"
AST = os.path.join(sandbox.HOME, "asterisk")
os.makedirs(AST + "/etc/asterisk/app")


class Fake(pbx.Asterisk):
    """Reads the files on reload and answers like the real console (22.12)."""
    def __init__(self):
        super().__init__(AST)
        self.ends, self.ctx, self.deaf, self.down, self.reloads = [], {}, False, False, 0

    def run(self, command, timeout=10):
        if self.down:
            raise pbx.PbxError("the phone system isn't running, or this app may not talk to it")
        got = self.read(("pjsip.conf", "extensions.conf"))
        if command == "module reload res_pjsip.so" and not self.deaf:
            self.reloads += 1
            self.ends = re.findall(r"^\[([^\]]+)\]\ntype=endpoint", got["pjsip.conf"], re.M)
        elif command == "dialplan reload" and not self.deaf:
            self.ctx, cur = {}, None
            for l in got["extensions.conf"].splitlines():
                if m := re.match(r"\[(.+)\]", l):
                    cur = self.ctx.setdefault(m[1], [])
                elif m := re.match(r"exten => ([^,]+),1,(.*)", l):
                    cur.append((m[1], m[2]))
        elif command == "pjsip show endpoints":
            return "\n Endpoint:  <Endpoint/CID....>  <State.....>  <Channels.>\n" + "".join(
                f"\n Endpoint:  {e}{'' if e.startswith('t') else '/' + e}      Unavailable   0 of inf\n" for e in self.ends)
        elif command.startswith("dialplan show pbx-"):
            c = command.split()[-1]
            return f"[ Context '{c}' created by 'pbx_config' ]\n" + "".join(
                f"  '{e}' =>        1. {a}              [extensions.conf:2]\n" for e, a in self.ctx.get(c, []))
        elif command == "core show uptime seconds":
            return "System uptime: 77\nLast reload: 5\n"
        elif command == "pjsip show contacts":
            return ("  Contact:  <Aor/ContactUri..............................> <Hash....> <Status> <RTT(ms)..>\n"
                    "  Contact:  5910/sip:5910@192.0.2.30:5060               28e00717c2 Avail         4.278\n"
                    "  Contact:  trunk-gw-1/sip:192.0.2.1:5060               ec2ac809ed Unavail         nan\n")
        elif command == "core show channels concise":
            return "PJSIP/trunk-gw-1-00000002!trunk-gw-1!5901!2!Up!Echo!!1000!!!3!4!!1798256837.2\n"
        return ""


def refused(f, *a, **k):
    try:
        f(*a, **k)
    except ValidationError as e:
        return str(e)
    raise AssertionError("should have been refused")


# ---- patterns, the Cisco way
for ios, want in (("1...", "_1XXX"), ("[2-4]...$", "_[2-4]XXX"), ("7T", "_7."), ("4[2,6]..", "_4[26]XX"), ("911", "_911"), ("*5.", "_*5X")):
    assert pbx.asterisk_pattern(ios) == want, ios
for bad in ("", "T", "1XXX", "1...,n,System(x)", "[4-2]..", "[]", "1]", "N.."):
    refused(pbx.asterisk_pattern, bad)
print("patterns OK")

# ---- lines, many at once; nothing typed can break out of the files
fake = Fake()
p = pbx.Pbx(os.path.join(sandbox.HOME, "data", "pbx.json"), fake, wait=0)
assert p.status()["running"] and p.status()["lines"] == []
p.setup(trunks=[{"name": "GW-1", "host": "192.0.2.1", "device": "gw"}], networks=["198.51.100.7/24"])
new = p.add_lines("5910-5919", name="Bench")
assert len(new) == 10 and new[0]["name"] == "Bench 5910" and len({l["password"] for l in new}) == 10
p.add_lines("5901", kind="echo", name="Echo")
p.setup(routes=[{"pattern": "1...", "to": "gw-1"}, {"pattern": "7T", "to": "gw-1", "strip": 1, "add": "9"}])
files = fake.read(("pjsip.conf", "extensions.conf"))
assert "permit=192.0.2.1/255.255.255.255\npermit=198.51.100.0/255.255.255.0" in files["pjsip.conf"]
assert "exten => _7.,1,Dial(PJSIP/9${FILTER(0-9*#+,${EXTEN:1})}@trunk-gw-1,60)" in files["extensions.conf"]
come_in = files["extensions.conf"].split("[trunk-gw-1]")[1]
assert "include => pbx-lines" in come_in and "pbx-routes" not in come_in, "a router's call must not go back to a router"
for bad in ("a]\n[x", "x;y", "a\\b", 'q"', "${EXTEN}", "x" * 41):
    refused(p.add_lines, "5930", name=bad)
refused(p.add_lines, "5930", password="short")
refused(p.add_lines, "5930", password="has;semicolon-in-it")
refused(p.add_lines, "5930-5932", password="same-for-all-of-them")
assert "already" in refused(p.add_lines, "5905-5910") and "emergencies" in refused(p.add_lines, "911")
refused(p.add_lines, "3000-3999")
refused(p.setup, networks=["0.0.0.0/0"])
assert "still goes" in refused(p.setup, trunks=[])
refused(p.setup, routes=[{"pattern": "1...", "to": "gone"}])
refused(p.setup, routes=[{"pattern": "1...", "to": "gw-1", "strip": 5}])
assert len(p.read()["lines"]) == 11 and fake.read(files) == files, "a refused change leaves everything alone"
print("lines OK")

# ---- changing one
old = next(l for l in p.read()["lines"] if l["ext"] == "5911")
l = p.edit_line("5911", ext="5971", name="Desk", password="")
assert l["password"] == old["password"] and l["name"] == "Desk"
assert p.edit_line("5971", new_password=True)["password"] != old["password"]
p.edit_line("5912", off=True)
assert "5912" not in fake.ends and "5971" in fake.ends and "5911" not in fake.ends
p.remove_lines([str(n) for n in range(5913, 5920)])
assert [l["ext"] for l in p.read()["lines"]] == ["5901", "5910", "5912", "5971"]
assert oct(os.stat(p.path).st_mode & 0o777) == "0o600"
print("edit OK")

# ---- Asterisk doesn't take it, or isn't there: nothing changes
files, rec = fake.read(files), p.read()
for how in ("deaf", "down"):
    setattr(fake, how, True)
    try:
        p.add_lines("5950")
        raise AssertionError(how)
    except pbx.PbxError as e:
        assert ("5950" in str(e) and "old setup is back" in str(e)) if how == "deaf" else "isn't running" in str(e), e
    setattr(fake, how, False)
    assert fake.read(files) == files and p.read() == rec, how
print("undo OK")

# ---- what the page sees
st = p.status()
assert "password" not in json.dumps(st) and st["up"] == 77
assert next(l for l in st["lines"] if l["ext"] == "5910")["seen"] == {"address": "192.0.2.30", "up": True, "state": "Avail", "ms": 4.278}
assert not st["trunks"][0]["seen"]["up"]
assert st["calls"] == [{"who": "GW-1", "dialed": "5901", "state": "Up", "app": "Echo", "caller": "1000", "secs": 4}]
assert not st["emergency"]

# ---- the router's half
RUN = f"""version 15.0
hostname GW
dial-peer voice 1000 pots
 destination-pattern 1000
 port 1/0/0
dial-peer voice 7 voip
 description keep me
 destination-pattern 597.
 session target ipv4:192.0.2.9
dial-peer voice 1600 voip
 description {pbx.PEER_NOTE}
 destination-pattern 88..$
 session protocol sipv2
 session target ipv4:{US}
"""
node = callaudit.Node("gw", "GW", RUN)
cmds, stuck = pbx.peer_commands(node, ["5901", "5910", "5911", "5971"], US)
assert cmds[0] == "no dial-peer voice 1600 voip", "an old peer of ours that no line needs goes"
assert [c for c in cmds if "pattern" in c] == [" destination-pattern 5901$", " destination-pattern 591[0-1]$"]
assert list(stuck) == ["5971"] and "keep me" in stuck["5971"] and not any("voice 7 " in c for c in cmds)
after = callaudit.Node("gw", "GW", callaudit.apply_text(RUN, cmds))
assert pbx.reach(after, ["5901", "5911"], US) == {"5901": None, "5911": None}
assert pbx.peer_commands(after, ["5901", "5910", "5911"], US) == ([], {})
assert "ip address trusted list" in " ".join(pbx.peer_commands(callaudit.Node("n", "N", RUN.replace("15.0", "15.2")), ["5901"], US)[0])
print("router OK")

# ---- over the web, with the dropdown entry
import app                                          # noqa: E402
assert not any(d["id"] == "pbx" for d in app.app.test_client().get("/api/devices").json["devices"]) or os.path.isdir("/opt/asterisk")
app._pbx = p
sandbox.config({"devices": [{"id": "gw", "name": "GW", "role": "router", "transport": "ssh", "ssh": {"host": "192.0.2.1"}}]})


class Sess:
    connected, hostname, last_error, raw, sent, saved = True, "GW", None, RUN, [], 0

    def run(self, cmd, timeout=0, **k):
        return self.raw if "running" in cmd else "Cisco IOS"

    def apply_config(self, cmds, timeout=0):
        self.sent.append(list(cmds))
        self.raw = callaudit.apply_text(self.raw, cmds)
        return [], []

    def save_config(self):
        self.saved += 1
        return True

    def describe(self):
        return "test"


sess = Sess()
app.hub.session = lambda dev: sess
app._our_address = lambda host: US
c = app.app.test_client()
d = c.get("/api/devices").json["devices"]
assert d[-1]["id"] == "pbx" and d[-1]["role"] == "pbx" and d[-1]["name"] == "Phone System"
assert c.get("/api/state?device=pbx").json["connected"]
r = c.get("/api/pbx").json
assert r["server"] == US and r["devices"][0]["host"] == "192.0.2.1" and "password" not in json.dumps(r)
r = c.post("/api/pbx/lines", json={"numbers": "5920-5921", "name": "Web"}).json
assert r["added"] == 2 and len(r["phones"][0]["password"]) == 16
assert c.get("/api/pbx/lines/5920/password").json["phones"][0]["password"] == r["phones"][0]["password"]
assert c.get("/api/pbx/lines/5901/password").status_code == 404
r = c.post("/api/pbx/lines", json={"ext": "5921", "new_ext": "5922", "name": "Web"}).json
assert r["phones"][0]["ext"] == "5922", "a new number is a new user name, so the page shows it"
assert c.post("/api/pbx/lines", json={"ext": "5922", "new_ext": "5922", "note": "x"}).json["phones"] == []
assert c.delete("/api/pbx/lines", json={"exts": ["5922"]}).json["ok"]
assert c.post("/api/pbx/lines", json={"numbers": "5920"}).status_code == 400
assert c.get("/api/pbx/reach?trunk=nope").status_code == 400
r = c.get("/api/pbx/reach?trunk=gw-1").json
assert r["commands"] and r["lines"]["5920"] and "5971" in r["stuck"]
pre = c.post("/api/pbx/reach", json={"trunk": "gw-1", "preview": True}).json
assert not sess.sent, "a look changes nothing"
assert c.post("/api/pbx/reach", json={"trunk": "gw-1", "commands": ["reload"]}).status_code == 409 and not sess.sent
r = c.post("/api/pbx/reach", json={"trunk": "gw-1", "commands": pre["commands"], "save": True}).json
assert r["ok"] and r["saved"] and sess.sent == [pre["commands"]] and app._backups.versions("gw")
assert c.get("/api/pbx/reach?trunk=gw-1").json["commands"] == []
print("web OK\nALL PASS")
