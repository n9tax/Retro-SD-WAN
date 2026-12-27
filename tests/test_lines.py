"""Which phone lines have something plugged in (router/linetest.py), against a
pretend 2911 whose line chips and log behave like the real one's:

    .venv/bin/python tests/test_lines.py
"""
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                   # noqa: E402

DEV = "gw"
sandbox.config({"devices": [{"id": DEV, "name": "GW", "role": "router", "transport": "telnet",
                             "telnet": {"host": "127.0.0.1", "port": 1}},
                            {"id": "other", "name": "GW2", "role": "router", "transport": "telnet",
                             "telnet": {"host": "127.0.0.1", "port": 1}}],
                "call_audit": {"systems": [{"id": "total-control", "name": "Total Control", "numbers": "6000"}]}})
import app as A                                  # noqa: E402
from router import linetest as L                 # noqa: E402

PHONES = {"1/0/0", "1/0/7", "1/0/8", "1/0/9"}


class FakeRouter:
    """Lines 0-7 on the old chip, 8-23 on the 3240. drop: every n-th reading
    is not logged. log_size: the router only keeps that much."""

    def __init__(self, ports=24, phones=PHONES, drop=0, log_size=8192, chip="3240", refuses=False, stuck=(), own=False):
        self.lock = threading.RLock()
        self.n, self.phones, self.drop, self.log_size = ports, set(phones), drop, log_size
        self.chip, self.refuses, self.stuck = chip, refuses, set(stuck)
        self.own, self.owns = own, 0       # has Cisco's own test, how often it was asked
        self.off, self.offhook, self.dead, self.calls = {}, set(), set(), ""
        self.log, self.reads, self.writes, self.logging = "", 0, [], True
        self.late = []                  # (when it reaches the log, text): up to a second after the reading

    def retry_now(self):
        pass

    def volts(self, port, new):
        full = 53057184 if new else 0x2264
        if port in self.dead or port in self.off:
            t = time.monotonic() - self.off.get(port, 0)
            tau = ((.09 if new else .17) if port in self.phones else
                   .010 if new else .024)              # as measured on the real one
            v = full * (.5 if new and port in self.phones else 1) * 2.718 ** (-t / tau)
            return int(v) if v > full * .01 else (0x1FFFE4F0 if new else 0xFFF0)       # a hair below zero
        return full

    def run(self, cmd, timeout=30, **_):
        with self.lock:
            return self._run(cmd)

    def _run(self, cmd):
        if cmd.startswith("show voice port summary"):
            only = re.search(r"include (\S+) ", cmd)
            rows = [f"{p:<16}--  fxs-ls      up    {'up  ' if p in self.offhook else 'dorm'} "
                    f"{'off-hook' if p in self.offhook else 'on-hook '} idle     y"
                    for p in (f"1/0/{i}" for i in range(self.n)) if not only or p == only.group(1)]
            return "\r\n".join(rows + ["0/3/0:23        01  isdn-voice  up    dorm none     none     y"])
        if cmd == "show call active voice brief":
            return self.calls
        if cmd == "show logging":
            while self.late and self.late[0][0] <= time.monotonic():
                self.log += self.late.pop(0)[1]
            return ("Syslog logging: enabled\r\n\r\nLog Buffer (8192 bytes):\r\n" if self.logging else
                    "Syslog logging: enabled\r\n") + self.log[-self.log_size:]
        m = re.match(r"test voice port (1/0/\d+) phone-detection$", cmd)
        if m:
            self.owns += 1
            if not self.own:
                return "                                  ^\r\n% Invalid input detected at '^' marker."
            if self.own == "odd":
                return ""
            if m[1] in self.offhook or self.own == "busy":
                return f"voice port {m[1]} is not in idle state"
            if m[1] in self.phones:
                return f" measured result 0x1A2B3C\r\n AC current = 1205 uA\r\n port {m[1]} has phone connected to"
            return (" measured result 0x76407\r\n AC current = 20 uA\r\n" * 5 + f" port {m[1]} may not have phone connected to")
        m = re.match(r"test voice port 1/0/(\d+) si-(reg|ram)-(read|write) (\d+)(?: (\w+))?$", cmd)
        assert m, cmd
        if self.refuses:
            return "                ^\r\n% Invalid input detected at '^' marker."
        n, kind, what, addr, val = int(m[1]), m[2], m[3], int(m[4]), m[5]
        port, new = f"1/0/{n}", n >= 8
        time.sleep(.004)
        if what == "write":
            assert (kind, addr) == ("reg", 30 if new else 6), f"wrote to the wrong place: {cmd}"
            self.writes.append((port, val))
            if val == "0":
                assert port not in self.offhook, "cut a line somebody was using"
                self.off[port] = time.monotonic()
            elif port not in self.stuck:
                self.off.pop(port, None)
            return ""
        self.reads += 1
        if self.drop and self.reads % self.drop == 0:
            return ""
        if kind == "ram":
            volts = self.volts(port, new) if addr == (2 if new else 7) else 0x51      # some other word
            v = f"RAM {'value' if new else 'location'} = 0x{volts:0{8 if new else 4}X}"
        else:
            state = 0 if port in self.off else 0x11 if port in self.offhook else 0x22
            v = f"Register {addr:02d} = 0x{ {0: 0x0B if new else 7}.get(addr, state):02X}"
        name = f"SiLabs Codec{' Chip ' + self.chip if new else ''} connected to DSP {int(new)}, channel {n}:"
        t = f"*Dec 26 21:{self.reads // 60 % 60:02d}:{self.reads % 60:02d}.{self.reads % 1000:03d}: "
        text = (f"{t}Values read from {name}\r\n{t}{'-' * 62}\r\n{t}{v}\r\n" if new else
                f"{t}\r\nValues read from {name}\r\n{'-' * 62}\r\n{v}\r\n\r\n{t}\r\n")
        self.late.append((max(time.monotonic() + .1 + .3 * (self.reads % 3), *(x[0] for x in self.late[-1:]), 0), text))
        return ""


def raises(kind, f):
    try:
        f()
    except kind as e:
        return e
    raise AssertionError(f"no {kind.__name__}")


def side_by_side(*fs):
    out, bad = [None] * len(fs), []

    def go(i, f):
        try:
            out[i] = f()
        except Exception as e:
            bad.append(e)
    ts = [threading.Thread(target=go, args=x) for x in enumerate(fs)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    if bad:
        raise bad[0]
    return out


def test_battery():
    good, lossy, small, busy = FakeRouter(), FakeRouter(drop=7), FakeRouter(log_size=1500), FakeRouter()
    busy.offhook = {"1/0/3"}

    def some(r, ports):
        seen = {}
        return {p: L.check_line(r, f"1/0/{p}", seen) for p in ports}
    a, b, c, d = side_by_side(lambda: some(good, (0, 1, 7, 8, 9, 10, 23)), lambda: some(lossy, (0, 1, 8, 10)),
                              lambda: some(small, (0, 1, 8, 10)), lambda: some(busy, (3, 4)))
    want = {0: "heard", 1: "empty", 7: "heard", 8: "heard", 9: "heard", 10: "empty", 23: "empty"}
    assert a == want, a
    assert b == c == {k: want[k] for k in (0, 1, 8, 10)}, (b, c)
    assert d == {3: "in use", 4: "empty"}, d
    for r in (good, lossy, small, busy):
        assert not r.off, "a line was left without battery"
        assert set(v for _, v in r.writes) == {"0", "2"}
    assert not [w for w in busy.writes if w[0] == "1/0/3"], "touched a line in use"
    print("battery test OK")


def test_refusals():
    """Nothing is ever written unless the chip is known and the line at rest."""
    old, other, mute = FakeRouter(refuses=True), FakeRouter(chip="3050"), FakeRouter()
    mute.logging = False
    assert raises(L.CantTest, lambda: L.check_line(old, "1/0/0", {})).whole
    e = raises(L.CantTest, lambda: L.check_line(other, "1/0/9", {}))
    assert not e.whole and "3050" in str(e), e
    assert "log" in str(raises(L.CantTest, lambda: L.check_line(mute, "1/0/0", {})))
    old.logging = False
    assert "line chips" in str(raises(L.CantTest, lambda: L.check_line(old, "1/0/0", {}))), "a log wouldn't help here"
    raises(ValueError, lambda: L.check_line(old, "1/0/0 si-reg-write 6 0", {}))
    assert not old.writes + other.writes + mute.writes
    stuck = FakeRouter(stuck={"1/0/1"})
    assert "1/0/1" in str(raises(L.LineDead, lambda: L.check_line(stuck, "1/0/1", {})))
    assert [v for _, v in stuck.writes] == ["0"] + ["2"] * 5, stuck.writes

    class Drops(FakeRouter):                     # the connection goes just after the battery is cut
        def _run(self, cmd):
            if self.off and "ram-read" in cmd and not getattr(self, "gone", 0):
                self.gone = 1
                raise ConnectionError("gone")
            return super()._run(cmd)
    d = Drops()
    raises(ConnectionError, lambda: L.check_line(d, "1/0/0", {}))
    assert not d.off, "the line stayed dead"
    print("refusals OK")


def test_own():
    """A router with a phone test of its own: that one, and no chip is touched."""
    r, seen = FakeRouter(own=True), {}
    assert [L.check_line(r, f"1/0/{p}", seen) for p in (0, 1, 7, 10)] == ["heard", "empty", "heard", "empty"]
    r.offhook = {"1/0/8"}
    assert L.check_line(r, "1/0/8", seen) == "in use" and r.owns == 4
    assert L.check_line(FakeRouter(own="busy"), "1/0/0", {}) == "in use"      # picked up just now
    e = raises(L.CantTest, lambda: L.check_line(FakeRouter(own="odd"), "1/0/0", {}))
    assert not e.whole, e
    assert not r.writes and not r.reads
    old, seen = FakeRouter(), {}
    assert [L.check_line(old, f"1/0/{p}", seen) for p in (0, 1)] == ["heard", "empty"]
    assert old.owns == 1, "asked again for a test it doesn't have"
    print("own test OK")


def test_marks():
    m = L.Marks(os.path.join(sandbox.HOME, "m.json"))
    dev = lambda p="1": (m.get("x").get(p) or {}).get("device")
    m.tested("x", "1", False)
    assert dev() is None and m.get("x")["1"]["tested"]
    m.used("x", "1", now=1000)                      # a modem: used, never heard
    m.tested("x", "1", False)
    assert dev() == "phone", "used but not hearable must stay marked"
    m.used("x", "1", modem=True, number="1023", now=1010)
    assert dev() == "modem" and m.modem_numbers() == {"1023"}
    m.tested("x", "1", False)
    m.used("x", "1", now=1020)
    assert dev() == "modem", "an ordinary call doesn't make it a phone"
    m.tested("x", "1", True)
    assert dev() == "phone", "swapped for a phone"
    m.tested("x", "1", False)
    assert dev() is None, "unplugged"
    m.tested("x", "2", True)                        # a phone's place taken by a modem
    m.used("x", "2", modem=True)
    m.tested("x", "2", False)
    assert dev("2") == "modem"
    assert L.Marks(m.path).get("x") == m.get("x")
    m.clear("x")
    assert m.get("x") == {} and L.Marks(m.path).d == {}
    print("marks OK")


def call(port, me, number, dur, me_calls=True):
    legs = [f"11A2 : 1 100ms.1 +1 pid:1 {'Answer' if me_calls else 'Originate'} {me} active", f" dur {dur} tx:1/1 rx:1/1",
            f" Tele {port} (1) [{port}] tx:1/1/0ms None noise:0 acom:0  i/0:0/0 dBm"]
    far = [f"11A2 : 2 100ms.1 +1 pid:2 {'Originate' if me_calls else 'Answer'} {number} active", f" dur {dur} tx:1/1 rx:1/1",
           " Tele 0/3/0:23 (2) [0/3/0.23] tx:1/1/0ms None noise:0 acom:0  i/0:0/0 dBm"]
    return "\r\n".join(legs + far)


def test_seen_and_check():
    """Through the app: use marks a line, a modem number makes it a modem, and
    the check fills in the rest."""
    c = A.app.test_client()
    r = A.hub.sessions[DEV] = FakeRouter(ports=12)
    look = lambda: (A._line_watcher.look(DEV), A._lines.get(DEV))[1]
    assert look() == {}
    r.offhook, r.calls = {"1/0/11"}, call("1/0/11", "1011", "6000", "00:00:12")
    assert look()["1/0/11"]["device"] == "phone", "too short to call it a modem"
    r.calls = call("1/0/11", "1011", "6000", "00:00:45")
    assert look()["1/0/11"]["device"] == "modem"
    # the modem it calls next on another line, seen from the called end
    r.offhook, r.calls = {"1/0/4"}, call("1/0/4", "1004", "1011", "00:01:00", me_calls=False)
    assert look()["1/0/4"]["device"] == "modem"
    r.offhook, r.calls = {"1/0/5"}, call("1/0/5", "1005", "5551234", "00:20:00")
    assert look()["1/0/5"]["device"] == "phone"
    r.offhook, r.calls = set(), ""

    class Shut:                                  # off, or the password is wrong
        def __init__(self, text): self.text = text
        def run(self, *_, **__): raise A.RouterError(self.text)
    waits = {}
    for text in ("connect failed: timed out", "connect failed: the device rejected the login (ssh)"):
        A.hub.sessions["other"] = Shut(text)
        A._line_watcher.look("other")
        waits[text] = A._line_watcher.not_before["other"] - time.time()
    assert [round(w, -2) for w in waits.values()] == [300, 86400], waits

    def state():
        j = c.get(f"/api/phones/check?device={DEV}").get_json()["check"]
        return j
    j = c.post("/api/phones/check", json={"device": DEV})
    assert j.status_code == 200, j.get_json()
    assert c.post("/api/phones/check", json={"device": DEV}).status_code == 409
    assert c.post("/api/phones/check/clear", json={"device": DEV}).status_code == 409
    t = time.time()
    while state()["running"] and time.time() - t < 60:
        time.sleep(.3)
    s = state()
    assert (s["running"], s["error"], s["cant"], s["done"]) == (False, None, None, 12), s
    assert (s["heard"], s["empty"]) == (4, 8), s
    got = {p: x["device"] for p, x in A._lines.get(DEV).items() if x["device"]}
    assert got == {**{p: "phone" for p in PHONES | {"1/0/5"}}, "1/0/4": "modem", "1/0/11": "modem"}, got
    assert not r.off
    r.refuses = True
    c.post("/api/phones/check", json={"device": DEV})
    while state()["running"]:
        time.sleep(.1)
    assert "line chips" in state()["cant"], state()
    assert A._lines.get(DEV)["1/0/0"]["device"] == "phone", "marks stay"
    assert c.post("/api/phones/check/clear", json={"device": DEV}).status_code == 200
    assert A._lines.get(DEV) == {} and state() is None
    print("seen and check OK")


side_by_side(test_battery, test_refusals, test_own, test_marks, test_seen_and_check)
print("ALL PASS")
