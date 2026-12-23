"""Interface status + traffic: parse `show interfaces`, turn byte counters
into live bit rates, and keep a short per-interface history for sparklines.

Rates come from counter deltas between two polls ("live"). The first poll
of a device, a counter reset, or a wrap falls back to IOS's own load-interval
average (the "5 minute input rate" line, "avg"), so a freshly opened
dashboard shows sensible numbers immediately.
"""
import collections
import contextvars
import re
import threading
import time

from .switch import short_ifname

# The fields the dashboard needs, as one IOS `include` regex — cuts the
# transfer ~4x versus the full output, which matters on slow consoles.
# Platforms whose `include` can't do alternation return nothing matching
# and the caller falls back to the unfiltered command.
FILTERED_CMD = ("show interfaces | include line protocol|Description:|"
                "Internet address|BW |-duplex|input rate|output rate|"
                "packets input|packets output|input errors|output errors|"
                "Input queue")
FULL_CMD = "show interfaces"

_HEAD_RE = re.compile(
    r"^(\S+) is (administratively down|up|down|deleted)"
    r"(?:\s*\(([^)]*)\))?, line protocol is (up|down|dormant)"
    r"(?:\s*\(([^)]*)\))?")
_RATE_RE = re.compile(
    r"(\d+) (second|minute)s? (input|output) rate (\d+) bits/sec, (\d+) packets/sec")
_PKTS_RE = re.compile(r"(\d+) packets (input|output), (\d+) bytes")
_ERR_RE = re.compile(r"(\d+) (input|output) errors")
_BW_RE = re.compile(r"\bBW (\d+) Kbit")
_IP_RE = re.compile(r"Internet address is (\S+)")
_DESC_RE = re.compile(r"^\s*Description: (.*)$")
_SPEED_RE = re.compile(r"(Full|Half|Auto)-duplex, ([^,]+)")
_QUEUE_RE = re.compile(r"Input queue: \d+/\d+/(\d+)/\d+.*Total output drops: (\d+)")

# Logical interfaces whose traffic is also counted on a physical port.
# Excluded from the device totals (not from the table) to avoid counting
# the same bytes twice.
_LOGICAL = ("Vlan", "Loopback", "Tunnel", "Port-channel", "NVI", "Virtual",
            "Dialer", "Null", "BDI", "Multilink")


def parse_show_interfaces(text):
    """`show interfaces` (full or filtered) -> [{name, ...}] in device order."""
    out, cur = [], None
    for raw in text.replace("\r", "").splitlines():
        m = _HEAD_RE.match(raw)
        if m:
            name, status, sreason, proto, preason = m.groups()
            cur = {
                "name": name, "short": short_ifname(name),
                "status": status, "protocol": proto,
                # switches say why a port is down: (notconnect), (err-disabled)
                "reason": sreason or preason or "",
                "description": "", "ip": None, "bw_kbps": None,
                "duplex": None, "speed": None,
                "in_bytes": None, "out_bytes": None,
                "in_pkts": None, "out_pkts": None,
                "in_errors": None, "out_errors": None,
                "in_drops": None, "out_drops": None,
                "avg_in_bps": None, "avg_out_bps": None, "avg_window": None,
            }
            out.append(cur)
            continue
        if cur is None:
            continue
        line = raw.strip()
        if (d := _DESC_RE.match(raw)):
            cur["description"] = d.group(1).strip()
        elif (d := _IP_RE.search(line)):
            cur["ip"] = d.group(1)
        if (d := _BW_RE.search(line)):
            cur["bw_kbps"] = int(d.group(1))
        if (d := _SPEED_RE.search(line)):
            cur["duplex"], cur["speed"] = d.group(1).lower(), d.group(2).strip()
        if (d := _RATE_RE.search(line)):
            n, unit, direction, bps, _pps = d.groups()
            cur[f"avg_{'in' if direction == 'input' else 'out'}_bps"] = int(bps)
            cur["avg_window"] = f"{n}{'s' if unit == 'second' else 'm'}"
        if (d := _PKTS_RE.search(line)):
            pk, direction, by = d.groups()
            k = "in" if direction == "input" else "out"
            cur[f"{k}_pkts"], cur[f"{k}_bytes"] = int(pk), int(by)
        for d in _ERR_RE.finditer(line):
            cur[f"{'in' if d.group(2) == 'input' else 'out'}_errors"] = int(d.group(1))
        if (d := _QUEUE_RE.search(line)):
            cur["in_drops"], cur["out_drops"] = int(d.group(1)), int(d.group(2))
    return out


def state_of(i):
    """One word for the dashboard: up / down / admin / err."""
    if i["status"] == "administratively down":
        return "admin"
    if "err-disabled" in (i.get("reason") or ""):
        return "err"
    if i["status"] == "up" and i["protocol"] == "up":
        return "up"
    return "down"


def is_logical(name):
    return name.startswith(_LOGICAL) or "." in name


class TrafficTracker:
    """Per-device previous sample + rolling history. Thread-safe; shared by
    every browser watching the dashboard, so two open tabs don't each
    compute rates against a different baseline."""

    def __init__(self, history=180):
        self._lock = threading.Lock()
        # dev -> {ifname: (t, in_bytes, out_bytes, in_err, out_err, source,
        #                  in_drops, out_drops)}
        self._prev = {}
        self._last = {}     # dev -> (t, result) for throttling
        self._hist = collections.defaultdict(
            lambda: collections.defaultdict(
                lambda: collections.deque(maxlen=history)))

    def cached(self, dev, max_age):
        with self._lock:
            hit = self._last.get(dev)
            if hit and time.time() - hit[0] < max_age:
                return hit[1]
        return None

    def ingest(self, dev, ifaces, now=None, meta=None):
        """Attach live rates + deltas to parsed interfaces, record history.
        meta: extra fields for the result — "source" ("cli"/"snmp") and
        "sys" (SNMP system info). Counters from different sources don't mix
        (CLI counters can be cleared, SNMP's can't), so a change of source
        starts the rates over rather than inventing a spike."""
        now = now or time.time()
        meta = meta or {}
        source = meta.get("source", "cli")
        with self._lock:
            prev = self._prev.get(dev, {})
            cur = {}
            for i in ifaces:
                name = i["name"]
                i["state"] = state_of(i)
                i["logical"] = is_logical(name)
                i["in_bps"], i["out_bps"], i["rate_src"] = (
                    i["avg_in_bps"], i["avg_out_bps"], "avg")
                i["in_errors_delta"] = i["out_errors_delta"] = 0
                # dropped packets (input queue / output drops, ifIn/OutDiscards):
                # the count since the last poll and the rate per second
                i["in_drops_delta"] = i["out_drops_delta"] = 0
                i["in_dps"] = i["out_dps"] = None
                p = prev.get(name)
                if p and p[5] != source:
                    p = None
                if (p and i["in_bytes"] is not None
                        and i["out_bytes"] is not None):
                    dt = now - p[0]
                    din, dout = i["in_bytes"] - p[1], i["out_bytes"] - p[2]
                    if dt > 0.5 and din >= 0 and dout >= 0:
                        i["in_bps"] = int(din * 8 / dt)
                        i["out_bps"] = int(dout * 8 / dt)
                        i["rate_src"] = "live"
                    if i["in_errors"] is not None and p[3] is not None:
                        i["in_errors_delta"] = max(0, i["in_errors"] - p[3])
                    if i["out_errors"] is not None and p[4] is not None:
                        i["out_errors_delta"] = max(0, i["out_errors"] - p[4])
                    for k, j in (("in", 6), ("out", 7)):
                        now_d = i.get(f"{k}_drops")
                        if now_d is not None and len(p) > j and p[j] is not None and dt > 0.5:
                            d = now_d - p[j]
                            if d >= 0:                       # a cleared counter: no reading
                                i[f"{k}_drops_delta"] = d
                                i[f"{k}_dps"] = round(d / dt, 3)
                bw = (i["bw_kbps"] or 0) * 1000
                i["util_in"] = (round(i["in_bps"] / bw, 4)
                                if bw and i["in_bps"] is not None else None)
                i["util_out"] = (round(i["out_bps"] / bw, 4)
                                 if bw and i["out_bps"] is not None else None)
                cur[name] = (now, i["in_bytes"], i["out_bytes"],
                             i["in_errors"], i["out_errors"], source,
                             i.get("in_drops"), i.get("out_drops"))
                if i["in_bps"] is not None or i["out_bps"] is not None:
                    # [t, in_bps, out_bps, in drops/s, out drops/s]
                    self._hist[dev][name].append(
                        (round(now, 1), i["in_bps"] or 0, i["out_bps"] or 0,
                         i["in_dps"] or 0, i["out_dps"] or 0))
            self._prev[dev] = cur
            phys = [i for i in ifaces if not i["logical"]]
            result = {
                **meta,
                "source": source,
                "ts": now,
                "interfaces": ifaces,
                "totals": {
                    "up": sum(1 for i in ifaces if i["state"] == "up"),
                    "count": len(ifaces),
                    "phys_up": sum(1 for i in phys if i["state"] == "up"),
                    "phys_count": len(phys),
                    "in_bps": sum(i["in_bps"] or 0 for i in phys),
                    "out_bps": sum(i["out_bps"] or 0 for i in phys),
                    "err_ifaces": [i["name"] for i in ifaces
                                   if i["in_errors_delta"]
                                   or i["out_errors_delta"]],
                    "in_dps": round(sum(i["in_dps"] or 0 for i in phys), 3),
                    "out_dps": round(sum(i["out_dps"] or 0 for i in phys), 3),
                    "drop_ifaces": [i["name"] for i in ifaces
                                    if i["in_drops_delta"] or i["out_drops_delta"]],
                },
            }
            self._last[dev] = (now, result)
            return result

    def history(self, dev, since=0.0):
        """{ifname: [[t, in_bps, out_bps], ...]} strictly newer than since."""
        with self._lock:
            return {name: [list(s) for s in dq if s[0] > since]
                    for name, dq in self._hist.get(dev, {}).items()}

    def last(self, dev):
        """(timestamp, result) of the device's latest poll, or None."""
        with self._lock:
            return self._last.get(dev)


# ---------------- whole-network status (dashboard overview) ----------------

HOT_UTIL = 0.8       # a link this full is worth a warning
# a port dropping at least this many packets a second is worth a warning;
# QoS-shaped WAN links drop a little all the time, which the chart shows
DROP_ALERT_PPS = 1.0


class Skip(Exception):
    """Raised by a Fleet poll function to decline a background poll."""


def alerts_for(ifaces):
    """What deserves attention on one device: err-disabled ports, ports that
    are down but look like they should be up (they have a description or an
    address — a bare unused switch port says "notconnect" and is ignored),
    errors climbing since the last poll, ports dropping packets steadily
    (DROP_ALERT_PPS) and links running hot."""
    out = []
    for i in ifaces:
        name, st = i["name"], i["state"]
        if st == "err":
            out.append({"if": name, "sev": "bad", "kind": "err", "text": "err-disabled"})
        elif (st == "down" and "." not in name
              and (i.get("reason") or "") not in ("notconnect", "monitoring")
              and (i.get("description") or i.get("ip"))):
            out.append({"if": name, "sev": "bad", "kind": "down",
                        "text": "down" + (f" — {i['description']}" if i.get("description") else "")})
        rising = (i.get("in_errors_delta") or 0) + (i.get("out_errors_delta") or 0)
        if rising:
            out.append({"if": name, "sev": "warn", "kind": "errors", "text": f"+{rising} errors"})
        dps = (i.get("in_dps") or 0) + (i.get("out_dps") or 0)
        if dps >= DROP_ALERT_PPS:
            out.append({"if": name, "sev": "warn", "kind": "drops",
                        "text": f"dropping {dps:.1f} packets/s"})
        util = max(i.get("util_in") or 0, i.get("util_out") or 0)
        if util >= HOT_UTIL and not i.get("logical"):
            out.append({"if": name, "sev": "warn", "kind": "hot", "text": f"{util:.0%} utilised"})
    return out


def compact(i):
    """One interface, just what the overview draws."""
    return {"n": i["name"], "s": i["state"], "r": i.get("reason") or "",
            "i": i.get("in_bps"), "o": i.get("out_bps"),
            "u": max(i.get("util_in") or 0, i.get("util_out") or 0) or None,
            "e": (i.get("in_errors_delta") or 0) + (i.get("out_errors_delta") or 0),
            "di": i.get("in_dps"), "do": i.get("out_dps"),
            "d": i.get("description") or "", "l": bool(i.get("logical")),
            "bw": i.get("bw_kbps")}


class Fleet:
    """Status of every monitored device for the dashboard overview. Stale
    devices are polled in parallel — never two polls of one device at once —
    for a bounded time, then it answers with what it has, so a slow or dead
    device never holds up the rest. `poll(dev)` does the actual read (and
    feeds the TrafficTracker); it raises when the device can't be reached."""

    def __init__(self, tracker, poll, workers=16, history=360):
        from concurrent.futures import ThreadPoolExecutor
        self.tracker, self.poll = tracker, poll
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fleet")
        self._lock = threading.Lock()
        self.inflight = {}      # dev -> future
        self.errors = {}        # dev -> (t, message)
        self._agg = collections.deque(maxlen=history)

    def _run(self, dev, background):
        try:
            self.poll(dev, background)
            with self._lock:
                self.errors.pop(dev, None)
        except Skip:                     # not polled in the background: no verdict
            pass
        except Exception as e:           # unreachable, auth, timeouts...
            with self._lock:
                self.errors[dev] = (time.time(), str(e))
        finally:
            with self._lock:
                self.inflight.pop(dev, None)

    def refresh(self, devs, max_age, wait, background=False):
        """Poll every device whose newest answer (data or error) is older than
        max_age; wait up to `wait` seconds for them. `background` polls may
        be declined by poll() (it raises Skip) — e.g. CLI-only devices."""
        from concurrent.futures import wait as wait_all
        futs = []
        now = time.time()
        with self._lock:
            for d in devs:
                if d in self.inflight:
                    futs.append(self.inflight[d])
                    continue
                last, err = self.tracker.last(d), self.errors.get(d)
                newest = max(last[0] if last else 0, err[0] if err else 0)
                if now - newest >= max_age:
                    # the poll runs as whoever asked
                    f = self.pool.submit(contextvars.copy_context().run, self._run, d, background)
                    self.inflight[d] = f
                    futs.append(f)
        if futs:
            wait_all(futs, timeout=wait)

    def snapshot(self, devs, stale_after):
        """{dev: status} plus one aggregate traffic sample (sum of physical
        ports over devices with fresh data) for the overview chart."""
        now = time.time()
        out, tin, tout, fresh = {}, 0, 0, 0
        din = dout = 0.0
        with self._lock:
            inflight, errors = set(self.inflight), dict(self.errors)
        for d in devs:
            last, err = self.tracker.last(d), errors.get(d)
            down = bool(err and (not last or err[0] >= last[0]))
            e = {"polling": d in inflight, "polled_at": last[0] if last else None,
                 "error": err[1] if down else None, "stale": False,
                 "totals": None, "alerts": [], "interfaces": [],
                 "source": None, "sys": None}
            if last:
                ifs = last[1]["interfaces"]
                e.update(totals=last[1]["totals"], alerts=alerts_for(ifs),
                         source=last[1].get("source"), sys=last[1].get("sys"),
                         interfaces=[compact(i) for i in ifs],
                         stale=now - last[0] > stale_after)
                if not down and not e["stale"]:
                    tin += last[1]["totals"]["in_bps"]
                    tout += last[1]["totals"]["out_bps"]
                    din += last[1]["totals"].get("in_dps") or 0
                    dout += last[1]["totals"].get("out_dps") or 0
                    fresh += 1
            if down:
                e["health"] = "down"
            elif not last:
                e["health"] = "polling" if e["polling"] else "unknown"
            elif any(a["sev"] == "bad" for a in e["alerts"]):
                e["health"] = "bad"
            elif e["alerts"] or e["stale"]:
                e["health"] = "warn"
            else:
                e["health"] = "ok"
            out[d] = e
        if fresh:
            with self._lock:
                if not self._agg or now - self._agg[-1][0] >= 2:   # many viewers, one sample
                    # [t, in_bps, out_bps, in drops/s, out drops/s]
                    self._agg.append((round(now, 1), tin, tout, round(din, 3), round(dout, 3)))
        return out

    def history(self, since=0.0):
        with self._lock:
            return [list(s) for s in self._agg if s[0] > since]
