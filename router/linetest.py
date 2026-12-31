"""Which analog lines have a phone or a modem plugged in.

Two kinds of evidence, one mark per line (`Marks`):

- used: somebody took the line off the hook. Works on every router.
- heard: `check_line`. An IAD2430 has a test of its own (`test voice port ...
  phone-detection`): it measures the current a phone's ringer lets through,
  1205 uA with a phone and about 20 without on an IAD2432 (15.1(4)M7). The port
  must be up and idle. A phone is found in half a second, an empty line takes
  eleven. Other routers get the battery test: the line's battery is cut for a
  fifth of a second and the voltage read twice. The ringer capacitor in a phone holds
  its charge, an empty line drops at once. Silent, and only on lines that are
  on the hook. Needs `test voice port ... si-reg-read`, i.e. a module with
  Silicon Labs line chips. Proven on a 2911 (15.0(1)M4) with an EVM-HD-8FXS/DID
  and two EM3-HDA-8FXS: phones on four lines, nineteen empty ones. A US Robotics modem
  is NOT heard, it has next to no ringer.

A router can't hear that a call is a modem call ("InfoType=speech", no DSP on
it), so a modem is a line that stays connected to a number modems answer.

No Flask, no threads: app.py runs it.
"""
import json
import os
import re
import threading
import time

ON_HOOK = 0x22          # chip's line state: asked for 2 (on the hook), is 2
MODEM_AFTER = 30        # seconds on a modem's number; nobody listens to one that long

# chip name in the router's log -> register with the line state, RAM word with
# the voltage of the ring wire, its width in bits, its value on an idle line,
# and how much of that must be left after 0.05 s and 0.2 s for a phone
CHIPS = {
    "": {"line": 6, "volts": 7, "bits": 16, "rest": (6000, 13000), "left": (.25, .10)},           # Si3220
    "3240": {"line": 30, "volts": 2, "bits": 29, "rest": (30e6, 90e6), "left": (.12, .05)},
}

_PORT = re.compile(r"^\d+(/\d+){1,2}$")
_FXS = re.compile(r"^\s*(\d+(?:/\d+){1,2})\s+--\s+fxs\S*\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)", re.M)
_CHIP = re.compile(r"SiLabs Codec(?: Chip (\w+))? connected")
_VALUES = {"reg": re.compile(r"Register \d+\s*= 0x([0-9A-Fa-f]+)"),
           "ram": re.compile(r"(?:RAM location|RAM value)\s*= 0x([0-9A-Fa-f]+)")}
_OWN = re.compile(r"(has|may not have) phone connected|(not in idle state)", re.I)
_REFUSED = re.compile(r"^\s*%\s*(?:Invalid|Unrecognized|Unknown|Ambiguous|Incomplete)", re.M | re.I)


class CantTest(Exception):
    """This line (whole=False) or this router can't be tested this way."""
    def __init__(self, text, whole=False):
        super().__init__(text)
        self.whole = whole


class LineDead(Exception):
    """The line was not seen to come back after the test."""


def fxs_ports(text):
    """`show voice port summary` -> {port: {up, idle, offhook}}, phone lines only"""
    return {p: {"up": admin == "up", "offhook": hook == "off-hook",
                "idle": (admin, hook, out) == ("up", "on-hook", "idle")}
            for p, admin, _oper, hook, out in _FXS.findall(text.replace("\r", ""))}


# ---------------- the battery test ----------------

def _log(sess):
    text = sess.run("show logging", timeout=30).replace("\r", "")
    if "Log Buffer" not in text:
        raise CantTest("it keeps no log, and that's where the readings appear "
                       "(logging buffered)", whole=True)
    return text.rstrip()


def _since(before, after):
    """What the log gained, None when that can't be told."""
    tail = before[-400:]
    i = after.rfind(tail)
    return None if i < 0 else after[i + len(tail):]


def _wait(sess, before, want, limit=3.5):
    """The readings that came into the log since `before`. The router takes
    them at once but writes them down up to two seconds later, and drops some
    when there are many. want: {"reg": n, "ram": n}
    -> (log text, {"reg": [...], "ram": [...]}), values None if some are missing."""
    end = time.monotonic() + limit
    while True:
        time.sleep(.15)
        text = _since(before, _log(sess)) or ""
        got = {k: [int(v, 16) for v in rx.findall(text)] for k, rx in _VALUES.items()}
        if all(len(got[k]) == n for k, n in want.items()):
            return text, got
        if time.monotonic() > end:
            return text, None


def _ask(sess, port, what):
    """what: "reg 6" or "ram 7" """
    kind, addr = what.split()
    out = sess.run(f"test voice port {port} si-{kind}-read {addr}" + (" 1" if kind == "reg" else ""))
    if _REFUSED.search(out):
        raise CantTest("it has no phone test of its own, and no line chips this app can read", whole=True)


def _level(chip, v):
    return abs(v - (1 << chip["bits"]) if v >> (chip["bits"] - 1) else v)


def _put_back(sess, port, chip):
    """Battery on again, and look that it is."""
    error = None
    for _ in range(5):
        try:
            sess.run(f"test voice port {port} si-reg-write {chip['line']} 2")
            before = _log(sess)
            _ask(sess, port, f"reg {chip['line']}")
            _, v = _wait(sess, before, {"reg": 1})
            if v and v["reg"][0] & 7:
                return
        except Exception as e:                      # keep trying, the line is dead meanwhile
            error = e
            time.sleep(1)
    raise LineDead(f"line {port} may be without battery: it couldn't be seen to come back"
                   + (f" ({error})" if error else "") + f". Shut voice-port {port} and enable it again.")


def _try_line(sess, port, seen):
    """-> True phone, False nothing, None try again"""
    chip = seen.get("chip") or CHIPS[""]          # the last line's chip is a good guess
    try:
        before = _log(sess)
    except CantTest:
        _ask(sess, port, "reg 0")                 # the better reason, if it can't do this either
        raise
    for what in ("reg 0", f"reg {chip['line']}", f"ram {chip['volts']}"):
        _ask(sess, port, what)
    text, v = _wait(sess, before, {"reg": 2, "ram": 1})
    names = set(_CHIP.findall(text))
    if len(names) != 1 or not v:
        return None
    name = names.pop()
    if name not in CHIPS or v["reg"][0] & 0x70:
        raise CantTest(f"line chip {name or hex(v['reg'][0])} is not one this test knows")
    if CHIPS[name] is not chip:
        seen["chip"] = CHIPS[name]
        return _try_line(sess, port, seen)
    seen["chip"] = chip
    if v["reg"][1] != ON_HOOK:
        return None
    rest = _level(chip, v["ram"][0])
    if not chip["rest"][0] <= rest <= chip["rest"][1]:
        return None
    before = _log(sess)
    read = f"test voice port {port} si-ram-read {chip['volts']}"
    try:
        sess.run(f"test voice port {port} si-reg-write {chip['line']} 0")
        t = time.monotonic()
        time.sleep(.055)
        sess.run(read)
        first = time.monotonic() - t
        time.sleep(max(0, .19 - first))
        sess.run(read)
        second = time.monotonic() - t
    finally:
        _put_back(sess, port, chip)
    _, v = _wait(sess, before, {"ram": 2}, limit=1)
    if not v or first > .13 or second > .29:      # one got lost, or read too late to judge
        return None
    left = [_level(chip, x) / rest >= need for x, need in zip(v["ram"], chip["left"])]
    return left[0] if left[0] == left[1] else None


def _own_test(sess, port, seen):
    """The router's own test. -> True phone, False nothing, None no such test
    here, "in use" """
    if seen.get("own") is False:
        return None
    out = sess.run(f"test voice port {port} phone-detection", timeout=60)
    m = _OWN.search(out)
    if m:
        seen["own"] = True
        return "in use" if m[2] else m[1].lower() == "has"
    if _REFUSED.search(out):
        seen["own"] = False
        return None
    raise CantTest(f"the router's own phone test said: {out.strip()[-120:] or 'nothing'}")


def check_line(sess, port, seen, tries=4):
    """-> "heard", "empty", "in use" or "unsure". Raises CantTest, LineDead,
    or what the session raises. seen: {} kept between the lines of a run."""
    if not _PORT.match(port):
        raise ValueError(f"bad port {port!r}")
    for n in range(tries):
        if n:
            time.sleep(.4 * n)               # the router limits how fast it logs
        with sess.lock:                      # nobody else's command between ours
            now = fxs_ports(sess.run(f"show voice port summary | include {port} ")).get(port)
            if not now or not now["idle"]:
                return "in use"
            got = _own_test(sess, port, seen)
            if got == "in use":
                return got
            if got is None:
                got = _try_line(sess, port, seen)
        if got is not None:
            return "heard" if got else "empty"
    return "unsure"


# ---------------- who is on the line ----------------

def seconds(dur):
    try:
        h, m, s = (int(x) for x in dur.split(":"))
        return h * 3600 + m * 60 + s
    except (AttributeError, ValueError):
        return 0


def users(ports, calls, modem_numbers):
    """-> {port: {modem, number}} for the lines somebody is using now.
    ports: fxs_ports(); calls: trunkview.assemble()["calls"]"""
    out = {p: {"modem": False, "number": None} for p, x in ports.items() if x["offhook"]}
    for c in calls:
        for leg in c["legs"]:
            if leg["port"] in out:
                far = c["called"] if leg["dir"] == "Answer" else c["calling"]
                out[leg["port"]] = {"number": leg["addr"],
                                    "modem": far in modem_numbers and seconds(c["dur"]) >= MODEM_AFTER}
    return out


class Marks:
    """data/lines.json: {device: {port: {used, tested, heard, modem, number}}}"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.reload()

    def reload(self):
        try:
            with open(self.path) as f:
                self.d = json.load(f)
        except (OSError, ValueError):
            self.d = {}

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f)
        os.replace(tmp, self.path)

    def used(self, dev, port, modem=False, number=None, now=None):
        now = now or time.time()
        with self.lock:
            r = self.d.setdefault(dev, {}).setdefault(port, {})
            new_modem = modem and not r.get("modem")
            if new_modem:
                r["modem"] = True
                r["heard"] = None            # what was heard before was something else
            if number:
                new_modem = new_modem or r.get("number") != number
                r["number"] = number
            if new_modem or now - (r.get("used") or 0) > 60:
                r["used"] = now
                self._save()

    def tested(self, dev, port, heard, now=None):
        with self.lock:
            r = self.d.setdefault(dev, {}).setdefault(port, {})
            if r.get("heard") and not heard:
                r.update(used=None, modem=False)          # it could be heard, and it's gone
            elif heard and r.get("heard") is False:
                r["modem"] = False                        # a phone where nothing was heard
            r.update(heard=heard, tested=now or time.time())
            self._save()

    def clear(self, dev):
        with self.lock:
            self.d.pop(dev, None)
            self._save()

    def modem_numbers(self):
        with self.lock:
            return {r["number"] for ports in self.d.values() for r in ports.values()
                    if r.get("modem") and r.get("number")}

    def get(self, dev):
        """-> {port: {device: phone/modem/None, how: heard/used/None, at, tested}}"""
        with self.lock:
            out = {}
            for p, r in self.d.get(dev, {}).items():
                on = bool(r.get("heard") or r.get("used"))
                how = "heard" if r.get("heard") else "used" if on else None
                out[p] = {"device": ("modem" if r.get("modem") else "phone") if on else None,
                          "how": how, "at": r.get("tested") if how == "heard" else r.get("used"),
                          "tested": r.get("tested")}
            return out
