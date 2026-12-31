"""The log server: reading messages, keeping them, and pointing gear here.

    .venv/bin/python tests/test_syslog.py
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                   # noqa: E402

ME, OLD = "127.0.0.1", "198.51.100.25"
DEVS = [{"id": "gw", "name": "GW", "role": "router", "transport": "telnet", "telnet": {"host": ME, "port": 1}},
        {"id": "sw", "name": "SW", "role": "switch", "transport": "ssh", "ssh": {"host": "192.0.2.7"}},
        {"id": "arc", "name": "ARC", "role": "tc", "transport": "telnet", "telnet": {"host": "127.0.0.3", "port": 1}}]
sandbox.config({"devices": DEVS})
import app as A                                  # noqa: E402
from router import syslog as L                   # noqa: E402
from router.generate import ValidationError      # noqa: E402


def test_parse():
    up = "Interface Serial0/3/0:23, changed state to up"
    for raw, want in {
        f"<187>67: *Dec 27 00:38:21.844: %LINK-3-UPDOWN: {up}": (3, "LINK-3-UPDOWN", "", up),
        f"<187>67: GW: Dec 27 00:38:21.844: %LINK-3-UPDOWN: {up}": (3, "LINK-3-UPDOWN", "GW", up),
        f"<187>67: GW: 000045: Dec 27 2026 00:38:21.844 CST: %LINK-3-UPDOWN: {up}": (3, "LINK-3-UPDOWN", "GW", up),
        f"<187>: 1w2d: %LINK-3-UPDOWN: {up}": (3, "LINK-3-UPDOWN", "", up),
        "<189>12: Dec 27 00:00:00: %SYS-5-CONFIG_I: Configured from console by a on vty0 (1.2.3.4)":
            (5, "SYS-5-CONFIG_I", "", "Configured from console by a on vty0 (1.2.3.4)"),
        "<190>9: Dec 27 00:00:00.1: Switch 1 R0/0: %PLATFORM_LOG-6-X_Y: hello": (6, "PLATFORM_LOG-6-X_Y", "", "hello"),
        "<191>70: *Dec 27 00:38:21.844: ISDN Se0/3/0:23 Q921: Net TX -> RRp": (7, "", "", "ISDN Se0/3/0:23 Q921: Net TX -> RRp"),
        "<30>Dec 26 18:01:02 UDM dnsmasq[123]: query 100% done": (6, "dnsmasq", "UDM", "query 100% done"),
        # UniFi: the console says its name twice, the rest puts serial number, model and firmware first
        "<30>Dec 26 18:01:02 GATE GATE systemd[1]: x.service: Deactivated": (6, "systemd", "GATE", "x.service: Deactivated"),
        "<14>Dec 26 18:01:02 AP 0123456789ab,U6+-8.9.6+21891: kernel: sh (1): ok": (6, "kernel", "AP", "sh (1): ok"),
        "<14>Dec 26 18:01:02 SW 0123456789ab,USW-Lite-8-PoE-8.0.10+17910: : cfgmtd[23]: done": (6, "cfgmtd", "SW", "done"),
        "<14>Dec 26 18:01:02 SW 0123456789ab,USW-Pro-8.0.10+17910: syslog: cfgmtd[2]: a: b": (6, "cfgmtd", "SW", "a: b"),
        "<13>Dec 26 18:01:02 AP 0123456789ab,U6-Lite-8.9.6+21891: syswrapper[3][4]: up": (5, "syswrapper", "AP", "up"),
        "<13>Dec  6 18:01:02 host just words": (5, "", "host", "just words"),
        "<165>1 2026-12-27T00:00:00Z pbx asterisk 12 ID [x y=\"a]\"] no]": None,
        "<34>1 2026-12-27T00:00:00.003Z pbx asterisk - ID47 - it broke": (2, "asterisk", "pbx", "it broke"),
        '<187>At 01:06:44, Facility "IP Routing Process", Level "UNUSUAL":: Save Failed, x="y".':
            (3, "IP Routing Process", "", 'Save Failed, x="y".'),
        "no number at all": (5, "", "", "no number at all"), "<999>odd": (5, "", "", "odd"), "": (5, "", "", ""),
    }.items():
        m = L.parse(raw.encode())
        if want:
            assert (m["level"], m["code"], m["host"], m["text"]) == want, (raw, m)
    m = L.parse(b"<189>\xff\x00\x1b[31m<script>" + b"x" * 9000)
    assert "\x1b" not in m["text"] and "\x00" not in m["text"] and len(m["text"]) <= L.LONGEST
    print("reading OK")


def test_store():
    log = L.Log(os.path.join(sandbox.HOME, "s.sqlite"), days=30, max_mb=1)
    now = time.time()
    log.add([(now - 40 * 86400, "1.1.1.1", "", 5, "OLD-5-X", "too old"), (now - 7200, "1.1.1.1", "", 3, "LINK-3-UPDOWN", "Serial0/3/0:23 down"),
             (now, "1.1.1.2", "udm", 6, "", "50% of_all")])
    log.tidy(force=True)
    text = lambda **k: [r["text"] for r in log.find(**k)]           # noqa: E731
    assert text() == ["50% of_all", "Serial0/3/0:23 down"]
    assert text(level=3) == text(words="updown 0/3/0") == text(ips=["1.1.1.1"]) == ["Serial0/3/0:23 down"]
    assert text(words="50%") == text(words="UDM") == text(hours=1) == ["50% of_all"]
    assert text(words="5_%") == text(words="' OR 1=1 --") == text(ips=[]) == []
    s = log.senders()
    assert (s["1.1.1.1"]["day"], s["1.1.1.1"]["bad"], s["1.1.1.2"]["host"]) == (1, 1, "udm"), s
    log.add([(now + i, "1.1.1.3", "", 7, "", f"{i} " + "x" * 400) for i in range(6000)])
    assert log.size_mb() > 1
    log.tidy(force=True)
    left = log.find(limit=1000)
    assert log.size_mb() <= 1 and left[0]["text"].startswith("5999 ") and len(left) > 500, log.size_mb()
    # following: everything in order, even when there's more than one page
    first = left[500]["id"]
    got = log.find(after=first, limit=100)
    assert [r["id"] for r in got] == list(range(first + 100, first, -1))
    assert log.find(before=first, limit=1)[0]["id"] == first - 1
    print("keeping OK")


RUN = """service timestamps log datetime msec
no logging buffered
interface Loopback0
 ip address 127.0.0.1 255.255.255.255
!
interface FastEthernet0/0
 ip address 192.0.2.7 255.255.255.0
!
logging trap debugging
logging source-interface FastEthernet0/0
logging 198.51.100.25
logging host 198.51.100.26 transport udp port 5514
line con 0
 logging synchronous
end
"""


def test_plan():
    assert L.sends_to(RUN) == [OLD, "198.51.100.26"]
    p = L.plan(RUN.replace("\n", "\r\n"), ME, "10.9.9.9")
    assert p["commands"] == ["logging source-interface Loopback0", "logging trap informational", "logging host 10.9.9.9",
                             "no logging 198.51.100.25", "no logging host 198.51.100.26 transport udp port 5514"], p
    assert p["undo"] == ["logging source-interface FastEthernet0/0", "logging trap debugging", "no logging host 10.9.9.9",
                         "logging 198.51.100.25", "logging host 198.51.100.26 transport udp port 5514"], p
    assert p["gone"] == [OLD, "198.51.100.26"]
    done = "no logging on\ninterface Vlan1\n ip address 127.0.0.1 255.0.0.0\nlogging source-interface Vlan1\nlogging 10.9.9.9\n"
    assert L.plan(done, ME, "10.9.9.9")["commands"] == ["logging on"]
    assert L.plan(done.replace("no logging on\n", ""), ME, "10.9.9.9")["commands"] == []
    assert L.plan("interface Vlan1\n ip address 127.0.0.1 255.0.0.0\n", ME, "10.9.9.9")["commands"] == \
        ["logging source-interface Vlan1", "logging host 10.9.9.9"]
    try:
        L.plan(RUN, "192.0.2.99", "10.9.9.9")
        raise AssertionError("it doesn't have that address")
    except ValidationError:
        pass
    cert = "crypto pki certificate chain X\n certificate self-signed 01\n  3082 0330\n  \tquit\n"
    assert L.unsaved("Building configuration...\n! x\nntp clock-period 1\n" + cert + RUN, "! y\nntp clock-period 2\n" + RUN) == []
    assert L.unsaved(RUN + "ip cef\n", RUN + "no ip cef\n") == ["ip cef", "no no ip cef"]
    print("commands OK")


class Gear:
    """says: does it send a message when it leaves config mode?"""

    def __init__(self, says=True, refuse=(), lists="", startup=RUN):
        self.startup = "Using 9 out of 99 bytes\n!\n" + startup
        self.says, self.refuse, self.lists, self.sent, self.saved = says, refuse, lists, [], 0

    def retry_now(self): pass

    def run(self, cmd, **_):
        return self.lists if cmd == "list syslogs" else self.startup if "startup" in cmd else RUN

    def apply_config(self, lines, **_):
        self.sent += lines
        if self.says:
            say(f"<189>1: Dec 27 00:00:00: %SYS-5-CONFIG_I: Configured, {len(self.sent)}")
        return [], [{"command": l, "output": "  ^\r\n% Invalid input"} for l in lines if l in self.refuse]

    def save_config(self):
        self.saved += 1
        return True


def say(text, src=ME):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((src, 0))
        s.sendto(text.encode(), (ME, A._syslog.port))


def until(f, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if v := f():
            return v
        time.sleep(.05)
    raise AssertionError("it never came")


def test_app():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((ME, 0))
        A._syslog.port = s.getsockname()[1]
    A._need_admin, c = lambda: None, A.app.test_client()
    who = {"name": "admin", "admin": True}
    A.app.before_request_funcs.setdefault(None, []).append(lambda: setattr(A.g, "user", who))
    get = lambda q="": c.get("/api/logs" + q).get_json()                  # noqa: E731
    point = lambda dev, **k: c.post("/api/logs/point", json={"device": dev, **k})   # noqa: E731
    assert point("gw").status_code == 409, "the server is off"
    assert c.post("/api/logs/settings", json={"enabled": True}).status_code == 200
    say("<187>5: Dec 27 00:00:00: %LINK-3-UPDOWN: Serial1 down")
    say("<30>Dec 27 00:00:00 udm kernel: hello", src="127.0.0.2")
    rows = until(lambda: (r := get()["rows"]) and len(r) == 2 and r)
    assert {(r["who"], r["code"]) for r in rows} == {("GW", "LINK-3-UPDOWN"), ("udm", "kernel")}, rows
    assert [r["who"] for r in get("?who=gw")["rows"]] == ["GW"] and [r["who"] for r in get("?who=127.0.0.2")["rows"]] == ["udm"]
    assert get("?who=sw")["rows"] == [] and len(get("?level=3&q=serial1&after=x")["rows"]) == 1
    A.hub.dev_state("gw")["raw_config"] = RUN
    st = c.get("/api/logs/state").get_json()
    gw = next(x for x in st["gear"] if x["id"] == "gw")
    assert st["running"] and (gw["day"], gw["bad"], gw["to"]) == (1, 1, [OLD, "198.51.100.26"]), st
    assert [x["address"] for x in st["others"]] == ["127.0.0.2"]

    # pointing a router here
    pointed = RUN.replace(OLD, "10.9.9.9").replace("198.51.100.26", "10.9.9.9").rstrip() + "\nend\n"
    A.refresh_state = lambda dev: {"raw_config": pointed}
    A._our_address = lambda host: "10.9.9.9"
    r = A.hub.sessions["gw"] = Gear()
    p = point("gw", preview=True).get_json()
    assert p["gone"] == [OLD, "198.51.100.26"] and not r.sent, p
    j = point("gw").get_json()
    assert j["ok"] and j["saved"] and r.sent == p["commands"], j
    A.hub.state.clear()                    # as after a restart: it still knows
    st = c.get("/api/logs/state").get_json()
    assert set(next(x for x in st["gear"] if x["id"] == "gw")["to"]) == {"10.9.9.9"}, st
    r = A.hub.sessions["gw"] = Gear(startup=RUN.replace("line con 0\n", ""))
    j = point("gw").get_json()
    assert j["ok"] and not j["saved"] and j["unsaved"] == 1 and not r.saved, "somebody's own change isn't saved along"
    real, A._syslog.wait_for = A._syslog.wait_for, lambda ip, t, s: real(ip, t, .5)
    r = A.hub.sessions["gw"] = Gear(says=False)
    j = point("gw").get_json()
    assert not j["ok"] and j["undone"] and not j["saved"] and not r.saved and r.sent[-1].startswith("logging host 198"), j
    r = A.hub.sessions["gw"] = Gear(refuse=["logging host 10.9.9.9"])
    j = point("gw").get_json()
    assert not j["ok"] and "Invalid" in j["error"] and not r.saved, j
    r = A.hub.sessions["arc"] = Gear(lists="SYSLOG SINKS\n 198.51.100.25  COMMON  LOG_AUTH 1 NO\n")
    j = point("arc").get_json()
    assert j["ok"] and r.sent == ["delete syslog 198.51.100.25", "add syslog 10.9.9.9 loglevel common"] and r.saved, (j, r.sent)

    for bad in ({"days": 0}, {"max_mb": "x"}, {"days": True, "max_mb": 1}):
        assert c.post("/api/logs/settings", json=bad).status_code == 400, bad
    assert c.post("/api/logs/settings", json={"days": 7, "max_mb": 50}).status_code == 200
    assert (A._syslog.log.days, A.load_settings()["syslog"]["max_mb"]) == (7, 50)

    # a burst arrives whole, and switching off loses nothing
    for i in range(300):
        say(f"<190>{i}: Dec 27 00:00:00: %TEST-6-N: {i}")
        if i % 50 == 0:
            time.sleep(.01)
    time.sleep(.3)
    assert c.post("/api/logs/settings", json={"enabled": False}).status_code == 200
    assert len(get("?limit=1000&q=TEST-6-N")["rows"]) == 300 and A._syslog.lost == 0
    assert not A._syslog.running and not A.load_settings()["syslog"]["enabled"]
    # a taken port is reported, not fatal
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("0.0.0.0", A._syslog.port))
        r = c.post("/api/logs/settings", json={"enabled": True})
        assert r.status_code == 409 and "port" in r.get_json()["error"]
    print("app OK")


test_parse()
test_store()
test_plan()
test_app()
print("ALL PASS")

# the other server of a pair goes on getting the log, anybody else doesn't
from router import syslog as SL  # noqa: E402
RUNS = "interface Loopback0\n ip address 192.0.2.7 255.255.255.255\n!\nlogging source-interface Loopback0\nlogging 192.0.2.1\nlogging host 192.0.2.2\nlogging 192.0.2.3\n"
p = SL.plan(RUNS, "192.0.2.7", "192.0.2.1", "192.0.2.2")
assert p["commands"] == ["no logging 192.0.2.3"] and p["gone"] == ["192.0.2.3"], p
assert SL.plan(RUNS, "192.0.2.7", "192.0.2.1")["gone"] == ["192.0.2.2", "192.0.2.3"]
print("pair OK")
