"""The raw config page: what an edit turns into (router/confdiff.py), played into a small
model of a switch that stops listening when its management VLAN is gone.

    .venv/bin/python tests/test_confdiff.py
"""
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                   # noqa: E402
from router import confdiff as C                 # noqa: E402
from router.generate import ValidationError      # noqa: E402

HOST = "192.0.2.21"
HEAD = "Building configuration...\n!\nversion 16.6\nhostname SW\n!\n"
VLANS = "vlan 310-311,400 \n!\nvlan 402\n name LINK\n!\n"
PORTS = f"""interface GigabitEthernet1/0/20
 description server
 switchport access vlan 311
!
interface TenGigabitEthernet1/1/4
 description uplink
 switchport trunk allowed vlan 1,3,300,310,311,400,402
 switchport mode trunk
!
interface Vlan310
 ip address {HOST} 255.255.255.0
!
ip default-gateway 192.0.2.1
!
end
"""
OLD = HEAD + VLANS + PORTS


class Switch:
    """Knows VLANs, allowed lists and lines. Deaf once VLAN 310 or its way out is gone."""
    def __init__(self, text):
        root = C.parse_tree(text)
        self.vlans = {i: [x.line for x in n] for i, n in C._vlans(root).items()}
        self.ports = C._interfaces(text)
        self.at, self.heard = None, []

    def reachable(self):
        up = self.ports["TenGigabitEthernet1/1/4"]
        return 310 in self.vlans and ((a := C.allowed(up)) is None or 310 in a) and "shutdown" not in up

    def play(self, cmds):
        for raw in cmds:
            if not self.reachable():
                return False
            c = raw.strip()
            self.heard.append(c)
            if m := re.match(r"(no )?vlan ([\d,-]+)$", c):
                for i in C._ids(m[2]):
                    self.vlans.pop(i, None) if m[1] else self.vlans.setdefault(i, [])
                self.at = None if m[1] else self.vlans[max(C._ids(m[2]))]
            elif m := re.match(r"interface (.+)", c):
                self.at = self.ports.setdefault(m[1], [])
            elif c == "exit":
                self.at = None
            elif self.at is not None:
                word = c.removeprefix("no ")
                key = C._setting(word)
                if c.startswith("no " + C.ALLOWED):
                    self.at[:] = [x for x in self.at if not x.startswith(C.ALLOWED)]
                elif c.startswith("no "):
                    self.at[:] = [x for x in self.at if x != word]
                else:
                    if key:
                        self.at[:] = [x for x in self.at if C._setting(x) != key]
                    self.at.append(c)
        return self.reachable()


def state(text_or_switch):
    s = text_or_switch if isinstance(text_or_switch, Switch) else Switch(text_or_switch)
    return s.vlans, {n: (sorted(x for x in p if not x.startswith(C.ALLOWED)), C.allowed(p)) for n, p in s.ports.items()}


def ends_up(live, base, new):
    s = Switch(live)
    assert s.play(C.diff_configs(base, new)[0]), s.heard
    return s


# ---------------- the day it went wrong: a VLAN was added after the page was opened, then 320 allowed on the uplink
live = OLD.replace("vlan 310-311,400 \n", "vlan 310-311 \n!\nvlan 320\n name NEW \n!\nvlan 400 \n")
edit = OLD.replace("400,402\n", "400,402,320\n")
assert C.diff_configs(OLD, edit) == (["interface TenGigabitEthernet1/1/4", " switchport trunk allowed vlan add 320", "exit"], [])
s = ends_up(live, OLD, edit)
assert s.vlans == {310: [], 311: [], 320: ["name NEW"], 400: [], 402: ["name LINK"]}, s.vlans
assert not C.same(OLD, live) and C.same(OLD, OLD.replace("310-311,400 ", "400\n!\nvlan 310,311"))
# even an old page, which sends no base, must not take the management VLAN away
s = Switch(live)
assert s.play(C.diff_configs(live, edit)[0]) and {310, 311, 400} <= set(s.vlans)

# ---------------- regrouping alone is no edit
assert C.diff_configs(live, live.replace("vlan 310-311 \n!\n", "vlan 310\n!\nvlan 311\n!\n")) == ([], [])

# ---------------- other ways to write it
for line, want in ((" switchport trunk allowed vlan add 320\n", ["add 320"]), (" switchport trunk allowed vlan remove 3\n", ["remove 3"])):
    got = C.diff_configs(OLD, OLD.replace("400,402\n", "400,402\n" + line))[0]
    assert got == ["interface TenGigabitEthernet1/1/4", *[f" {C.ALLOWED} {w}" for w in want], "exit"], got
got = C.diff_configs(OLD, OLD.replace(" switchport trunk allowed vlan 1,3,300,310,311,400,402\n", ""))[0]
assert got[1] == f" no {C.ALLOWED}"
for bad in ("1,x", "5-2", "4095", "add", "banana 3"):
    try:
        C.diff_configs(OLD, OLD.replace("1,3,300,310,311,400,402", bad))
        raise SystemExit(f"{bad!r} was taken")
    except ValidationError:
        pass

# ---------------- replaced settings aren't removed first
new = OLD.replace(HOST, "192.0.2.99").replace("description server", "description files").replace("name LINK", "name ISP").replace("192.0.2.1\n", "192.0.2.254\n")
got = C.diff_configs(OLD, new)[0]
assert not [c for c in got if c.strip().startswith("no ")], got
assert C.diff_configs("interface Gi1\n no ip address\n shutdown\n", "interface Gi1\n ip address 10.0.0.1 255.0.0.0\n")[0] == [
    "interface Gi1", " no shutdown", " ip address 10.0.0.1 255.0.0.0", "exit"]
two = "interface Gi1\n ip address 10.0.0.1 255.0.0.0\n ip address 10.1.0.1 255.255.0.0 secondary\n"
assert C.diff_configs(two, two.replace(" ip address 10.1.0.1 255.255.0.0 secondary\n", ""))[0][1] == " no ip address 10.1.0.1 255.255.0.0 secondary"
assert C.diff_configs("no ip http server\n", "ip http server\n")[0] == ["ip http server"]

# ---------------- what would cut the app off, or leave ports dead, is named; harmless edits aren't
ask = lambda new, base=OLD: C.cutoff(OLD, C.diff_configs(base, new)[0], HOST)      # noqa: E731
assert ask(edit) == [] and ask(OLD.replace("description uplink", "description up")) == []
for new, word in ((OLD.replace("vlan 310-311,400", "vlan 311,400"), "VLAN 310"),
                  (OLD.replace("vlan 310-311,400", "vlan 310,400"), "GigabitEthernet1/0/20"),
                  (OLD.replace("300,310,311,400,402", "300,311,400,402"), "takes VLAN 310 off"),
                  (OLD.replace("1,3,300,310,311,400,402", "320"), "takes VLAN 310 off"),
                  (OLD.replace(" switchport mode trunk", " switchport mode trunk\n shutdown"), "trunk in use"),
                  (OLD.replace(HOST, "192.0.2.99"), "through this interface"),
                  (OLD.replace("ip default-gateway 192.0.2.1\n", ""), "default-gateway")):
    got = ask(new)
    assert got and word in " ".join(got), (word, got)

# ---------------- any edit ends where it should, and never in between without VLAN 310
rnd = random.Random(4)


def make():
    ids = {310} | {i for i in range(300, 330) if rnd.random() < .4}
    names = {i: f"V{rnd.randint(1, 4)}" for i in ids if i != 310 and rnd.random() < .3}
    plain = [i for i in ids if i not in names]
    lines = "".join(f"vlan {x} \n!\n" for x in C._lists(plain, rnd.choice((1, 3, 15)))) + "".join(f"vlan {i}\n name {n}\n!\n" for i, n in names.items())
    allow = {310} | {i for i in range(300, 330) if rnd.random() < .5}
    return HEAD + lines + PORTS.replace("allowed vlan 1,3,300,310,311,400,402", "allowed vlan " + C._lists(allow, 99)[0]).replace(
        "description server", f"description d{rnd.randint(1, 3)}").replace("access vlan 311", f"access vlan {rnd.randint(300, 303)}")


for _ in range(400):
    a, b = make(), make()
    s = ends_up(a, a, b)
    got, want = state(s), state(b)
    for v in got[0]:                             # `no name` leaves the default one
        got[0][v] = [x for x in got[0][v] if x in want[0][v]]
    assert got == want, (a, b, s.heard)
    # and an edit made on an old text leaves alone what others did since
    s = ends_up(make(), a, a.replace("description uplink", "description x"))
    assert s.heard == ["interface TenGigabitEthernet1/1/4", "description x", "exit"], s.heard
assert C._lists(range(1, 200, 2))[0].count(",") == 14

# ---------------- the same through the app
sandbox.config({"devices": [{"id": "sw", "name": "SW", "role": "switch", "transport": "ssh", "ssh": {"host": HOST}}], "backups": {"enabled": False}})
import app as A                                  # noqa: E402

now, sent = {"text": live}, []


class Session:
    hostname, mode = "SW", ""

    def apply_config(self, cmds, timeout=20):
        sent.append(cmds)
        return [{"command": c, "output": ""} for c in cmds], []


def fresh(dev):
    st = A.hub.dev_state(dev)
    st["raw_config"] = now["text"]
    return st


A.refresh_state, A.hub.session = fresh, lambda dev: Session()
c = A.app.test_client()


def post(path, **body):
    r = c.post(path + "?device=sw", json=body)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    return r.get_json()


r = post("/api/config/edit", config=edit, base=OLD, preview=True)
assert r["commands"][1] == " switchport trunk allowed vlan add 320" and r["ask"] == [] and "changed on the device" in r["warnings"][0] and not sent
r = post("/api/config/edit", config=edit, base=OLD)
assert r["ok"] and len(sent) == 1 and "no vlan" not in " ".join(sent[0]), sent
assert post("/api/config/edit", config=edit)["commands"] and "no vlan 310" not in " ".join(sent[-1])
sent.clear()
gone = OLD.replace("vlan 310-311,400", "vlan 311,400")
r = post("/api/config/edit", config=gone, base=OLD)
assert "VLAN 310" in r["ask"][0] and "results" not in r and not sent
assert post("/api/config/edit", config=gone, base=OLD, force=True)["ok"] and sent == [["no vlan 310"]]
sent.clear()
assert post("/api/switch/vlan", id=311, delete=True)["ask"] == ["no vlan 311: GigabitEthernet1/0/20 would go dead, still in that VLAN"] and not sent
assert post("/api/switch/vlan", id=400, delete=True)["ok"] and post("/api/switch/vlan", id=311, delete=True, force=True)["ok"] and len(sent) == 2
print("ALL PASS")
