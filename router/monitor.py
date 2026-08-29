"""Link-state watching: notice when something goes down.

The dashboard used to read interface state once when you opened it, so a
cable pulled afterwards looked exactly like a healthy network. This
samples state cheaply, diffs it against the previous sample, and keeps a
short event log of the transitions.

Deliberately built on `show ip interface brief` alone: one command
covers ethernet, subinterfaces and every T1 channel-group/PRI serial, so
a poll costs one round trip no matter how much hardware is in the box.
"""
import re
import threading
import time
from collections import deque


def parse_brief(text):
    """`show ip interface brief` -> {name: {ip, admin, oper}}.

    'Status' is the admin/line column and 'Protocol' the operational one;
    IOS prints 'administratively down', 'deleted', 'up', 'down'.
    """
    out = {}
    for line in (text or "").replace("\r", "").splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[0][0].isalpha() or parts[0] == "Interface":
            continue
        name, ip = parts[0], parts[1]
        proto = parts[-1]
        admin = " ".join(parts[4:-1]) if len(parts) > 5 else parts[-2]
        out[name] = {
            "ip": None if ip in ("unassigned", "unset") else ip,
            "admin": admin,
            "oper": proto,
            "up": proto.lower() == "up",
        }
    return out


def _shut(state):
    return state.get("admin", "").lower().startswith(("administratively",
                                                      "deleted"))


def is_interesting(name, state):
    """Ports that sit permanently shut aren't news; an interface that is
    administratively up but operationally down is. Async lines flap by
    nature (modem hardware) and would drown everything else."""
    if _shut(state):
        return False
    return not name.startswith(("Async", "Group-Async", "NVI", "Null"))


def transition_kind(old, new, name):
    """What kind of change to report, or None to stay quiet.

    A transition *into* shutdown is reported even though a permanently
    shut interface isn't: somebody just did that, and if it wasn't you
    it's worth knowing.
    """
    if name.startswith(("Async", "Group-Async", "NVI", "Null")):
        return None
    if old["up"] == new["up"]:
        return None
    if _shut(new) and not _shut(old):
        return "shutdown"
    if _shut(old) and not _shut(new):
        return "no-shutdown" if new["up"] else None
    if not is_interesting(name, new) and not is_interesting(name, old):
        return None
    return "up" if new["up"] else "down"


class LinkWatcher:
    """Per-device link state plus a shared event log."""

    def __init__(self, maxlen=200):
        self.lock = threading.Lock()
        self.state = {}                     # dev -> {name: state}
        self.events = deque(maxlen=maxlen)  # newest last
        self.seq = 0

    def update(self, dev, brief_text):
        """Diff a fresh sample against the last one for this device.
        Returns (current_state, new_events)."""
        cur = parse_brief(brief_text)
        new = []
        with self.lock:
            prev = self.state.get(dev)
            if prev is not None:
                for name, st in cur.items():
                    old = prev.get(name)
                    if old is None:
                        continue           # newly created interface, not news
                    kind = transition_kind(old, st, name)
                    if kind:
                        self.seq += 1
                        new.append({
                            "n": self.seq, "device": dev, "interface": name,
                            "up": st["up"], "kind": kind, "oper": st["oper"],
                            "admin": st["admin"],
                            "ip": st["ip"] or old.get("ip"),
                            "at": time.time(),
                        })
                for name, old in prev.items():
                    if name not in cur and is_interesting(name, old):
                        self.seq += 1
                        new.append({
                            "n": self.seq, "device": dev, "interface": name,
                            "up": False, "kind": "removed", "oper": "removed",
                            "admin": old.get("admin", ""), "ip": old.get("ip"),
                            "at": time.time(),
                        })
            self.state[dev] = cur
            self.events.extend(new)
        return cur, new

    def snapshot(self, dev=None, since=0):
        with self.lock:
            evs = [e for e in self.events if e["n"] > since
                   and (dev is None or e["device"] == dev)]
            state = dict(self.state.get(dev) or {}) if dev else {}
            seq = self.seq
        return {"interfaces": state, "events": evs, "cursor": seq}

    def clear_events(self):
        with self.lock:
            self.events.clear()
