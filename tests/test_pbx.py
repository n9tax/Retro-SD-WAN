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
        self.ends, self.ctx, self.deaf, self.down, self.reloads, self.mail = [], {}, False, False, 0, []

    def run(self, command, timeout=10):
        if self.down:
            raise pbx.PbxError("the phone system isn't running, or this app may not talk to it")
        got = self.read(("pjsip.conf", "extensions.conf", "voicemail.conf"))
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
        elif m := re.match(r"dialplan show (\d+)@pbx-phones", command):
            hit = [x for x in self.ctx["pbx-lines"] if x[0] == m[1]] or [
                x for x in self.ctx["pbx-routes"] if re.fullmatch(x[0][1:].replace("X", r"\d"), m[1])]
            return "".join(f"  '{e}' =>        1. {a}              [extensions.conf:2]\n" for e, a in hit[:1])
        elif command.startswith("dialplan show pbx-"):
            c = command.split()[-1]
            return f"[ Context '{c}' created by 'pbx_config' ]\n" + "".join(
                f"  '{e}' =>        1. {a}              [extensions.conf:2]\n" for e, a in self.ctx.get(c, []))
        elif command == "voicemail reload" and not self.deaf:
            self.mail = re.findall(r"^(\d+) => (\d+),([^,\n]+)", got["voicemail.conf"], re.M)
        elif command == "voicemail show users":
            return "Context    Mbox  User                      Zone       NewMsg\n" + "".join(
                f"pbx        {b:<5} {n:<25}                 0\n" for b, _, n in self.mail) if self.mail else \
                "There are no voicemail users currently defined\nCommand 'voicemail show users' failed.\n"
        elif command.startswith(("voicemail remove", "voicemail move")) and not self.deaf:
            _, what, box, _, folder, mid, *to = command.split()
            d = os.path.join(p.mail.folder, box)
            old = next(f[:-4] for f in os.listdir(f"{d}/{folder}") if f.endswith(".txt") and mid in open(f"{d}/{folder}/{f}").read())
            for ext in (".txt", ".wav"):
                if to:
                    os.makedirs(f"{d}/{to[0]}", exist_ok=True)
                    os.rename(f"{d}/{folder}/{old}{ext}", f"{d}/{to[0]}/{old}{ext}")
                else:
                    os.remove(f"{d}/{folder}/{old}{ext}")
        elif command.startswith("channel originate"):
            self.rang = command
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
print("web OK")

# ---- groups, menus, mailboxes: what a caller goes through
import base64                                       # noqa: E402
import io                                           # noqa: E402
import wave                                         # noqa: E402


def wav(secs=1, rate=8000):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(b"\1\2" * int(secs * rate))
    return b.getvalue()


def save(what, item, old=None):
    return c.post("/api/pbx/" + what, json={"old": old, "item": item, "zone": "America/Chicago"})


def ctx(name):
    return p.ast.read(["extensions.conf"])["extensions.conf"].split(f"\n[{name}]\n")[1].split("\n[")[0]


os.makedirs(p.greetings.folder)
c.post("/api/pbx/setup", json={"routes": [{"pattern": "1...", "to": "gw-1"}, {"pattern": "7T", "to": "gw-1", "strip": 1, "add": "9"},
                                          {"pattern": "555....", "to": "gw-1"}]})
assert save("boxes", {"box": "5910", "name": "Joe, desk", "pin": "8241", "catch": True}).json["ok"]
rec = p.read()
assert rec["zone"] == "America/Chicago" and next(l for l in rec["lines"] if l["ext"] == "5910")["then"] == "vm:5910"
assert "5910 => 8241,Joe  desk,,,tz=here" in p.ast.read(["voicemail.conf"])["voicemail.conf"]
assert "mailboxes=5910@pbx" in p.ast.read(["pjsip.conf"])["pjsip.conf"], "the lamp on the phone"
for bad in ("1", "1111", "1234", "12a4", ""):
    assert save("boxes", {"box": "5971", "name": "x", "pin": bad}).status_code == 400, bad
assert save("groups", {"ext": "5950", "name": "House", "members": "1000-1003, 5910", "secs": 20, "then": "vm:5910"}).json["ok"]
assert "Dial(Local/1000@pbx-routes&Local/1001@pbx-routes&Local/1002@pbx-routes&Local/1003@pbx-routes&PJSIP/5910,20,r)" in ctx("pbx-lines")
assert save("groups", {"ext": "5951", "members": "1000, 5910", "turns": True, "music": True, "secs": 9}).json["ok"]
assert "Dial(Local/1000@pbx-routes,9,m)\n same => n,Dial(PJSIP/5910,9,m)\n same => n,Hangup()" in ctx("pbx-lines")
for bad in ({"ext": "5950", "members": "1000"}, {"ext": "5901", "members": "1000"}, {"ext": "5952", "members": ""}, {"ext": "5952", "members": "2000"},
            {"ext": "5952", "members": "5950"}, {"ext": "5952", "members": "1000", "then": "vm:77"}, {"ext": "5952", "members": "1000", "then": "2000"},
            {"ext": "5952", "members": "1000-1099"}, {"ext": "5952", "members": ["1000&x"]}, {"ext": "5952", "members": "1000", "then": "again"}):
    assert save("groups", bad).status_code == 400, bad
r = c.post("/api/pbx/greetings", json={"name": "Hello", "text": "Hi there", "audio": base64.b64encode(wav()).decode()}).json
gid = r["id"]
assert c.get(f"/api/pbx/greetings/{gid}").data == wav() and c.get("/api/pbx/greetings/99").status_code == 404
for bad in (wav(rate=44100), wav(0.1), b"RIFFjunk", b""):
    assert c.post("/api/pbx/greetings", json={"name": "x", "audio": base64.b64encode(bad).decode()}).status_code == 400
assert save("menus", {"ext": "5960", "name": "Labs", "greeting": gid, "dial": True, "keys": {"1": "5910", "2": "1001", "9": "again", "0": "vm:5910"},
                      "wait": 4, "then": "5950"}).json["ok"]
m = ctx("pbx-menu-5960")
assert f"Background({p.greetings.folder}/{gid})" in m and "exten => 2,1,Goto(pbx-phones,1001,1)" in m and "exten => 9,1,Goto(s,ask)" in m
assert "include => pbx-short" in m and "pbx-routes" not in m and "pbx-phones\n" not in m
near = ctx("pbx-short")
assert "_1XXX" in near and "_7." not in near and "_555XXXX" not in near, "a caller from outside can't dial out again"
for bad in ({"keys": {"12": "5910"}}, {"keys": {"1": "5999"}}, {"greeting": "77"}, {"then": "x),System(y"}):
    assert save("menus", {"ext": "5961", **bad}).status_code == 400, bad
# what still points somewhere can't vanish, and a new number is followed
assert c.delete("/api/pbx/lines", json={"exts": ["5910"]}).status_code == 400
assert c.delete("/api/pbx/boxes", json={"which": "5910"}).status_code == 400
assert c.delete("/api/pbx/greetings", json={"id": gid}).status_code == 400
assert save("groups", {"ext": "5955", "name": "House", "members": "1000-1003, 5910", "secs": 20, "then": "vm:5910"}, "5950").json["ok"]
assert p.read()["menus"][0]["then"] == "5955"
assert c.post("/api/pbx/lines", json={"ext": "5910", "new_ext": "5930"}).json["ok"]
rec = p.read()
assert rec["menus"][0]["keys"]["1"] == "5930" and rec["groups"][-1]["members"][-1] == "5930"
assert c.get("/api/pbx/where?number=5955").json["to"] == "group" and c.get("/api/pbx/where?number=5960").json["kind"] == "menu"
assert "5960" in c.get("/api/pbx/reach?trunk=gw-1").json["lines"], "routers have to know groups and menus too"
print("call flow OK")

# ---- messages, and recording a greeting by phone
box = os.path.join(p.mail.folder, "5910")
os.makedirs(box + "/INBOX")
for i, who in enumerate(('"A <b>" <1000>', '"" <1001>')):
    open(f"{box}/INBOX/msg000{i}.wav", "wb").write(wav())
    open(f"{box}/INBOX/msg000{i}.txt", "w").write(f"[message]\norigmailbox=5910\ncallerid={who}\norigtime={1798256837 + i}\nduration=7\nmsg_id=17-{i}\n")
open(box + "/secret.conf", "w").write("[general]\npassword=9999\n")
r = c.get("/api/pbx/boxes/5910/messages").json["messages"]
assert [x["id"] for x in r] == ["17-1", "17-0"] and r[0]["secs"] == 7 and r[0]["new"]
u = "/api/pbx/boxes/5910/messages/"
assert c.get(u + "17-0").data == wav() and c.post(u + "17-0").json["ok"] and c.get(u + "17-0").data == wav()
b = c.get("/api/pbx").json["boxes"][0]
assert (b["new"], b["old"]) == (1, 1) and "8241" not in c.get("/api/pbx").text
assert c.delete(u + "17-1").json["ok"] and c.delete(u + "17-1").status_code == 400
assert c.get("/api/pbx/boxes/..%2f..%2fetc/messages").status_code in (400, 404) and c.get("/api/pbx/boxes/abc/messages").status_code == 400
assert save("boxes", {"box": "5930", "name": "Joe", "pin": ""}, "5910").json["ok"] and os.path.exists(box.replace("5910", "5930") + "/Old/msg0000.wav")
rec = p.read()
assert rec["boxes"][0]["pin"] == "8241" and rec["menus"][0]["keys"]["0"] == "vm:5930"
secret = box.replace("5910", "5930") + "/secret.conf"
assert os.path.exists(secret), "no new PIN typed: the one from the phone stays"
assert save("boxes", {"box": "5930", "name": "Joe", "pin": "7302"}, "5930").json["ok"] and not os.path.exists(secret)
assert c.post("/api/pbx/record", json={"number": "2000"}).status_code == 400 and c.post("/api/pbx/record", json={"number": "5901"}).status_code == 400
assert c.post("/api/pbx/record", json={"number": "1000"}).status_code == 200 and "Local/1000@pbx-callme/n extension s@pbx-record" in fake.rang
assert c.post("/api/pbx/greetings", json={"id": gid, "name": "Hello", "recorded": True}).status_code == 400
open(p.greetings.taken, "wb").write(wav(2))
assert c.get("/api/pbx/record").json == {"busy": False, "state": "done"}
assert c.post("/api/pbx/greetings", json={"id": gid, "name": "Hello", "recorded": True}).json["ok"] and c.get(f"/api/pbx/greetings/{gid}").data == wav(2)
assert not c.get("/api/pbx").json["speaks"] and c.post("/api/pbx/say", json={"text": "hi"}).status_code == 400
assert c.delete("/api/pbx/menus", json={"which": "5960"}).json["ok"] and c.delete("/api/pbx/greetings", json={"id": gid}).json["ok"]
assert not os.path.exists(p.greetings.path(gid))
print("messages OK\nALL PASS")
