"""Total Control settings: the catalog, reading and writing a page, the ARC's commands."""
import sys
sys.path.insert(0, __file__.rsplit("/", 2)[0])
from router import tcsettings as t
from router import totalcontrol as tc
from router.generate import ValidationError

SWITCH = f"{tc.E}.27.1.1.10"


class FakeNmc:
    """Two DSP cards. missing: OIDs its old code doesn't know; stuck: ones that keep their value."""
    def __init__(self):
        self.v, self.missing, self.stuck, self.refuse = {}, set(), set(), set()
        self.asked, self.sent, self.biggest = 0, [], 0

    def walk(self, oid):
        if oid == tc.OID["ent_type"]:
            k = f".{tc.E}.1.6.3."
            return {"13000": k + "33", "13001": k + "33", "13002": k + "33", "13025": k + "3",
                    "14000": k + "33", "14001": k + "33", "14025": k + "3", "17000": k + "1"}
        return {"1": "", "2": ""}

    def get(self, oids):
        self.asked += 1
        self.biggest = max(self.biggest, len(oids))
        if set(oids) & self.missing:
            return dict.fromkeys(oids)                       # SNMPv1: one bad apple
        return {o: 2 if o.split(".")[-2:-1] == ["7"] and self.sent and ".3.1.1.7." in o or ".1.7.1.1.7." in o
                else self.v.get(o, 1) for o in oids}

    def set(self, varbinds):
        if any(o in self.refuse for o, _, _ in varbinds):
            raise tc.TcError("NMC refused the SET: badValue")
        self.sent.append(varbinds)
        self.v.update({o: v for o, _, v in varbinds if o not in self.stuck})


def refused(f, *a):
    try:
        f(*a)
    except ValidationError:
        return True
    return False


def test_cards():
    n = FakeNmc()
    have = t.parts(n)
    assert have == {"slots": [13, 14], "modems": {13: 2, 14: 1}}, have
    assert [i for i, _ in t.instances("t1", have)] == ["13025", "14025"]
    assert len(t.instances("template", have)) == 8 and ("13002", "slot 13 modem 2") in t.instances("modem", have)
    n.missing = {f"{SWITCH}.13025"}
    d = t.read(n, "t1", "13025")
    ids = [s["id"] for g in d["groups"] for s in g["settings"]]
    assert SWITCH not in ids and len(ids) > 40, "one unknown object must not hide the rest"
    assert n.biggest <= 10
    n.missing = set()
    d = t.read(n, "t1", "13025")
    sw = next(s for g in d["groups"] for s in g["settings"] if s["id"] == SWITCH)
    assert sw["restart"] and sw["type"] == "enum"
    assert not d["groups"][0]["name"].startswith(("Alarms", "Readings")) and d["groups"][-1]["name"].startswith("Readings")
    assert [len(t.read_table(n, "t1", "13025", x["name"])["rows"]) for x in d["tables"]] == [24, 24]
    assert refused(t.read_table, n, "t1", "13025", "nope")
    for page, inst in (("template", "13000.2"), ("modem", "13001"), ("card", "14000"), ("nmc", "nmc")):
        assert t.read(n, page, inst)["groups"], page
    assert refused(t.read, n, "t1", "13001") and refused(t.read, n, "t1", "13025; x")


def test_write():
    n = FakeNmc()
    circuit = next(s for g in t.CATALOG["t1"]["groups"] for s in g["settings"] if s["name"] == "Circuit Identifier")["oid"]
    choice = next(s for g in t.CATALOG["t1"]["groups"] for s in g["settings"] if s["oid"] == SWITCH)["choices"][2][0]
    r = t.write(n, "t1", ["13025", "14025"], {SWITCH: str(choice), circuit: "T1-TEST-01"})
    assert all(x["ok"] for x in r) and len(r) == 4 and n.v[f"{SWITCH}.14025"] == choice
    n.stuck = {f"{SWITCH}.13025"}
    n.v[f"{SWITCH}.13025"] = 99
    n.refuse = {f"{circuit}.13025"}
    r = {x["id"]: x for x in t.write(n, "t1", ["13025"], {SWITCH: choice, circuit: "X"})}
    assert "kept its old value" in r[SWITCH]["error"] and r[circuit]["error"] == "the card refused it"
    assert refused(t.write, n, "t1", ["13025"], {SWITCH: 12345})
    assert refused(t.write, n, "t1", ["13025"], {"1.2.3": 1})
    assert refused(t.write, n, "t1", ["13025"], {})
    assert refused(t.check, {"name": "x", "type": "ip"}, "300.1.1.1") and refused(t.check, {"name": "x", "type": "int", "min": 0, "max": 5}, "6")
    assert refused(t.check, {"name": "x", "type": "text", "ro": True}, "y")
    row = t.CATALOG["t1"]["groups"]
    ts = next(g for g in row if g.get("table") and "Service" in g["name"])["settings"][0]
    n = FakeNmc()
    assert t.write(n, "t1", ["13025"], {f"{ts['oid']}/5": ts["choices"][0][0]})[0]["ok"]
    assert n.sent[0][0][0] == f"{ts['oid']}.13025.5"


def test_actions():
    for page, inst, what, want in (("t1", "13025", "save", 6), ("card", "13000", "save", 5), ("modem", "13001", "save", 7),
                                   ("template", "13000.3", "save", 19), ("template", "13000.3", "refresh", 27),
                                   ("template", "13000.1", "factory", 13), ("t1", "13025", "restore", 9)):
        n = FakeNmc()
        t.action(n, page, inst, what)
        assert n.sent == [[(f"{tc.OID['card_cmd']}.13000", "i", want)]], (page, what, n.sent)
    n = FakeNmc()
    t.action(n, "t1", "14025", "restart")
    assert n.sent == [[(f"{tc.OID['hw_cmd']}.14", "i", 4), (f"{tc.OID['hw_force']}.14", "i", 1)]]
    n = FakeNmc()
    assert refused(t.action, n, "nmc", "nmc", "factory") and refused(t.action, n, "nmc", "nmc", "restart")
    assert refused(t.action, n, "t1", "13025", "refresh") and not n.sent


AUTH = """RADIUS AUTHENTICATION SETTINGS
Local Authentication is:                   ENABLED
Remote Authentication is:                  DISABLED
Primary Server is:                         192.0.2.9
Primary Destination Port is:               1645
Retransmission  Timeout:                   3 seconds
Per Server Retry Count                     3
Vendor Specific Attribute:                 ENABLED
"""
RADIUS = """RADIUS SETTINGS
Authentication Algorithm:                  ROUND_ROBIN
Radius NAS-PORT id style:                  DENSITY BASED
Vendor Specific Attribute:                 DISABLED
"""


def test_arc():
    asked = []

    def run(c):
        asked.append(c)
        return {"show authentication settings": AUTH, "show radius settings": RADIUS}.get(c, "")
    v = {s["id"]: s for g in t.arc_read(run, "radius")["groups"] for s in g["settings"]}
    assert v["authentication remote"]["value"] == "DISABLED" and v["set authentication primary_server"]["value"] == "192.0.2.9"
    assert v["set authentication timeout"]["value"] == "3" and v["set authentication vsa"]["value"] == "ENABLED"
    assert v["set authentication per_server_retry_count"]["value"] == "3"
    assert v["set radius port_id_style"]["value"] == "DENSITY_BASED"
    assert v["set authentication primary_secret"]["value"] == ""
    c = t.arc_commands("radius", "", {"authentication remote": "ENABLED", "set authentication primary_server": "192.0.2.5",
                                      "set authentication primary_secret": "abc-123"})
    assert c == ["enable authentication remote", "set authentication primary_server 192.0.2.5",
                 "set authentication primary_secret abc-123"], c
    assert t.arc_unchanged(run, "radius", "", {"authentication remote": "ENABLED", "set authentication vsa": "ENABLED"}) \
        == ["Check users with RADIUS"]
    assert t.arc_commands("user", "guest", {"set user {i} message": "hello there"}) == ['set user guest message "hello there"']
    for page, inst, ch in (("user", "", {"set user {i} message": "x"}), ("user", "a b", {"set user {i} message": "x"}),
                           ("system", "", {"set system name": 'x" reboot'}), ("system", "", {"set system name": "x\rreboot"}),
                           ("system", "", {"reboot": "x"}), ("ntp", "", {"set ntp primary_server": "1.2.3.400"}),
                           ("ppp", "", {"set ppp receive_authentication": "SOMETHING"})):
        assert refused(t.arc_commands, page, inst, ch), (page, ch)
    assert t.list_command("pools", "add", {"name": "dial", "address": "192.0.2.10", "size": "20"}) \
        == "add ip pool dial initial_pool_address 192.0.2.10 size 20"
    assert t.list_command("dnsservers", "delete", {"order": "1"}) == "delete dns server preference 1"
    assert refused(t.list_command, "pools", "add", {"name": "a b"}) and refused(t.list_command, "x", "add", {})
    for text in ("CLI - Invalid Argument: settings", "ERROR - no such user"):
        assert tc.ARC_ERROR_RE.search(text)
    assert not any(tc.arc_blocked(f[2].replace("{i}", "x")) for p in t.ARC_PAGES.values() for f in p[2])


def test_clock():
    n, said = FakeNmc(), []
    t.set_clocks(lambda c: said.append(c) or "", n)
    assert said[0].startswith("set date ") and " time " in said[0] and len(n.sent) == 2
    try:
        t.set_clocks(lambda c: "CLI - Bad date", n)
        raise AssertionError("a refused date must not look fine")
    except tc.TcError:
        pass


for f in (test_cards, test_write, test_actions, test_arc, test_clock):
    f()
    print(f.__name__, "OK")
print("ALL PASS")
