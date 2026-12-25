"""Which T1 port is plugged into which, found out by listening.

The two ends of a PRI exchange a keepalive on the signalling channel every
10 to 30 seconds, and nothing keeps two different T1s in step. So reading
"Last input" on every router for a while gives each port its own rhythm, and
only the port on the other end of the cable has the same one. The packet
counters agree too when neither router has restarted. Only show commands are
used; nothing on a router changes and no calls are placed.
"""
import re

SLACK = 0.1            # seconds: reading the interface isn't instant


def command(port):
    return f"show interfaces serial {port} | include Last input|packets (in|out)put"


def parse(text):
    """-> (seconds since the last packet or None, (packets in, bytes in,
    packets out, bytes out) or None)"""
    m = re.search(r"Last input (\d+):(\d\d):(\d\d),", text)
    ago = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None
    i = re.search(r"(\d+) packets input, (\d+) bytes", text)
    o = re.search(r"(\d+) packets output, (\d+) bytes", text)
    return ago, tuple(map(int, i.groups() + o.groups())) if i and o else None


class Port:
    """What was heard on one T1. key: (device id, "0/3/0:23")"""

    def __init__(self, key, network_side):
        self.key, self.network = key, network_side
        self.beats = []         # [earliest, latest] moment of each keepalive
        self.count = None
        self.since = self.until = None      # nothing can have been missed in between

    def heard(self, before, after, text):
        """One reading, with the clock before and after it."""
        ago, count = parse(text)
        self.count = count or self.count
        if ago is None or ago > 300:
            return
        lo, hi = before - ago - 1, after - ago      # "22" is anything up to 23
        self.since = lo if self.since is None else min(self.since, lo)
        self.until = before
        for b in self.beats:
            if lo <= b[1] and hi >= b[0]:
                b[0], b[1] = max(b[0], lo), min(b[1], hi)
                return
        self.beats.append([lo, hi])


def _agree(a, b, slack=SLACK):
    """How many keepalives the two have in common; 0 if they don't match."""
    def hits(x, y):
        due = [t for t in x.beats if y.since - 1 <= t[0] and t[1] <= y.until]
        return due, [t for t in due if any(t[0] - slack <= u[1] and u[0] - slack <= t[1]
                                           for u in y.beats)]
    if not a.beats or not b.beats:
        return 0
    worst = None
    for due, hit in (hits(a, b), hits(b, a)):
        if not hit or len(hit) < 0.75 * len(due):
            return 0
        worst = min(len(hit), worst or len(hit))
    return worst


def _same_count(a, b):
    """One end received exactly what the other sent, or nearly: a keepalive
    can pass between the two readings."""
    if not a.count or not b.count:
        return False

    def near(x, y):
        return x[0] > 50 and abs(x[0] - y[0]) <= 1 and abs(x[1] - y[1]) <= 8
    return near(a.count[:2], b.count[2:]) or near(b.count[:2], a.count[2:])


def match(ports):
    """-> {"pairs": [(key, key)], "unsure": [[key, key, ...]], "alone": [key]}"""
    left, pairs = list(ports), []
    fits = {}
    for i, a in enumerate(ports):
        for b in ports[i + 1:]:
            # a PRI only comes up between a network side and a user side
            if a.network != b.network and _agree(a, b):
                # how good a match: 2 the packet counts agree as well,
                # 1 in step with no slack at all, 0 near enough
                good = 2 if _same_count(a, b) else 1 if _agree(a, b, 0) else 0
                fits.setdefault(a.key, {})[b.key] = fits.setdefault(b.key, {})[a.key] = good

    def take(least):
        found = True
        while found:
            found = False
            for a in list(left):
                mine = [k for k, c in fits.get(a.key, {}).items() if c >= least]
                if len(mine) != 1:
                    continue
                back = [k for k, c in fits[mine[0]].items() if c >= least]
                if back == [a.key]:
                    found = True
                    pairs.append((a.key, mine[0]))
                    left[:] = [p for p in left if p.key not in (a.key, mine[0])]
                    for k in list(fits):
                        fits[k] = {x: c for x, c in fits[k].items() if x not in (a.key, mine[0])}
                    fits.pop(a.key), fits.pop(mine[0])
                    break
    for least in (2, 1, 0):
        take(least)
    unsure = [[p.key, *fits[p.key]] for p in left if fits.get(p.key)]
    return {"pairs": pairs, "unsure": unsure, "alone": [p.key for p in left if not fits.get(p.key)]}
