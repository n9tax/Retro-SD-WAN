"""Total Control: parsers on real ARC 5.3.3 output, and the background modem reader."""
import sys
import time
sys.path.insert(0, __file__.rsplit("/", 2)[0])
from router import totalcontrol as tc

USERS = """USERS
                                  Login      Network
User Name                        Service     Service    Status   Type 
adm                              TELNET                 ACTIVE   LOGIN
                                                                 MANAGE    
boss                             TELNET  (D)            INACTIVE LOGIN
                                                                 MANAGE    
old                                          PPP    (D) DISABLE  NETWORK    
dialup                                       PPP        INACTIVE NETWORK    
"""
POOLS = """IP ADDRESS POOLS
Name                Address        Size InUse State   Route        Unused Priority Status
ippool           192.0.2.150/A  50   0     PUBLIC  NO_AGGREGATE 0      1        ACTIVE"""


def test_parsers():
    u = {x["name"]: x for x in tc.parse_users(USERS)}
    assert list(u) == ["adm", "boss", "old", "dialup"], u
    assert u["adm"]["types"] == ["LOGIN", "MANAGE"] and u["adm"]["network_service"] == ""
    assert (u["boss"]["login_service"], u["boss"]["status"], u["boss"]["disabled"]) == ("TELNET", "INACTIVE", False)
    assert u["old"]["disabled"] and u["old"]["network_service"] == "PPP" and u["old"]["types"] == ["NETWORK"]
    p = tc.parse_table(POOLS)
    row = dict(zip(p["columns"], p["rows"][0]))
    assert (row["Name"], row["Size"], row["InUse"], row["Status"]) == ("ippool", "50", "0", "ACTIVE"), p
    assert tc._sensor_name(".1.3.6.1.4.1.429.1.1.6.4.3", 1) == "fans"
    assert tc._rate(46) == 53333 and tc._rate(16) is None
    print("parsers OK")


class FakeNmc:
    """Three modems and a T1. Counts what is asked."""
    def __init__(self):
        self.status, self.asked = {13001: 1, 13002: 1, 13003: 1}, []
        self.ds0, self.slots = 2, 0

    def walk(self, oid):
        assert oid == tc.OID["ent_type"], oid       # walking a modem column takes minutes
        k = f".{tc.E}.1.6.3."
        return {"13000": k + "33", **{str(e): k + "33" for e in self.status}, "13025": k + "3", "17000": k + "1"}

    def get(self, oids):
        assert len(oids) <= 12, "the NMC answers tooBig"
        out = {}
        for o in oids:
            if o.startswith(tc.OID["mdm_status"] + "."):
                ei = int(o.rsplit(".", 1)[1])
                self.asked.append(ei)
                out[o] = self.status[ei]
            elif o.startswith(tc.OID["mdm_rx"] + "."):
                out[o] = 46
            elif o.startswith(tc.OID["mdm_span"] + ".") or o.startswith(tc.OID["mdm_bchan"] + "."):
                out[o] = 1
            elif o.startswith(tc.OID["ds0_status"] + "."):
                self.slots += 1
                out[o] = 23 if o.endswith(".24") else self.ds0 if o.endswith(".1") else 2
            elif o.startswith(tc.OID["ds0_chan"] + "."):
                out[o] = 255
        time.sleep(0.005)
        return {o: out.get(o) for o in oids}


def until(f):
    for _ in range(300):
        if f():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_watch():
    nmc = FakeNmc()
    w = tc.ModemWatch(nmc)
    w.HOT_EVERY = 0
    assert w.view()["modems"] == []                 # answers at once, reads behind
    until(lambda: w.view()["spans"] and len(w.view()["spans"][0]["timeslots"]) == 24)
    v = w.view()
    assert [m["channel"] for m in v["modems"]] == [1, 2, 3] and v["total"] == 3 and not v["nmc_error"]
    ts = v["spans"][0]["timeslots"]
    assert v["spans"][0]["slot"] == 13 and ts[23]["dchan"] and ts[0]["modem_channel"] is None
    assert v["modems"][0]["state"] == "idle" and v["modems"][0]["modulation"] is None
    nmc.status[13002] = 8
    until(lambda: w.view()["modems"][1]["state"] == "online")
    assert w.view()["modems"][1]["rx_bps"] == 53333
    del nmc.asked[:]
    time.sleep(0.5)
    assert nmc.asked.count(13002) > 2 * nmc.asked.count(13001), "a call is read more often"
    nmc.status[13002] = 1
    until(lambda: w.view()["modems"][1]["state"] == "idle")
    w._timeslots(13025, 1)
    nmc.slots = 0
    w.timeslot_changed(13025, 1)
    w.modem_changed(13, 3)
    del nmc.asked[:]
    w._hot()                                        # after a command: just those are read
    assert 13003 in nmc.asked and nmc.slots >= 4 and not w.recheck
    nmc.ds0 = 1                                     # "other" once: ask again, keep what was known
    w._timeslots(13025, 1)
    assert w.slots[13025, 1]["status"] == "idle"
    w._timeslots(13025, 1)
    assert w.slots[13025, 1]["status"] == "other"
    w.KEEP = 0
    until(lambda: not w.thread.is_alive())          # nobody looking: it stops
    print("modem watch OK")


class CmdNmc:
    """A card that takes a command, thinks, and answers; status: what its timeslot says after."""
    def __init__(self, results, status, code=1):
        self.results, self.status, self.code, self.sent = list(results), status, code, []

    def set(self, varbinds):
        self.sent.append(varbinds)

    def get(self, oids):
        if oids == [f"{tc.OID['ds0_status']}.13025.5"]:
            return {oids[0]: self.status}
        base = self.sent[0][0][0].split(".")
        i = len(tc.OID["ds0_cmd"].split(".")) - 1 if ".28.3.1." in self.sent[0][0][0] else \
            len(tc.OID["mdm_cmd"].split(".")) - 1 if ".6.12.1." in self.sent[0][0][0] else len(base) - 2
        want = [".".join(base[:i] + [str(int(base[i]) + n)] + base[i + 1:]) for n in (3, 4)]
        assert oids == want, (oids, want)
        return {oids[0]: self.results.pop(0) if len(self.results) > 1 else self.results[0], oids[1]: self.code}


def test_commands():
    n = CmdNmc([3, 2], 27)
    assert tc.ds0_command(n, 13025, 5, "hard_busy") is None and len(n.sent[0]) == 2
    assert "can take 2 minutes" in tc.ds0_command(CmdNmc([2], 2), 13025, 5, "hard_busy")
    assert "when the call ends" in tc.ds0_command(CmdNmc([2], 5), 13025, 5, "soft_busy")
    assert tc.ds0_command(CmdNmc([2], 2), 13025, 5, "in_service") is None
    try:
        tc.ds0_command(CmdNmc([5], 2, code=22), 13025, 5, "in_service")
        raise AssertionError("a refused command must not look fine")
    except tc.TcError as e:
        assert "unable to run (device disabled)" in str(e), e
    tc.modem_reset(CmdNmc([1, 3, 2], 2), 13, 1)
    n = CmdNmc([3, 2], 2)
    get, quiet = n.get, [1, 1]

    def silent(oids):                               # as the real one does while it saves
        if quiet:
            quiet.pop()
            raise tc.TcError("no SNMP response")
        return get(oids)
    n.get = silent
    tc.nmc_save(n)
    assert not quiet

    def refuse(varbinds):
        n.sent.append(varbinds)
        raise tc.TcError("NMC refused the SET")
    for results, fine in (([3, 3, 2], True), ([2], False)):
        n = CmdNmc(results, 2)
        n.set = refuse
        one = n.get
        n.get = lambda oids: {**one(oids + [oids[0].replace(".6.0", ".7.0")])} if len(oids) == 1 else one(oids)
        try:
            tc.nmc_save(n)
            assert fine, "a refused save must not look fine"
        except tc.TcError:
            assert not fine
    print("commands OK")


test_parsers()
test_commands()
test_watch()
print("ALL PASS")
