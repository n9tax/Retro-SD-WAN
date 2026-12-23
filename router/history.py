"""Stored traffic history (SQLite): every live rate the dashboard computes is
written into three tiers at once —

  tier 0  each sample as polled      kept raw_hours   (default 48 h)
  tier 1  5-minute buckets           kept min5_days   (default 30 d)
  tier 2  1-hour buckets             kept hour_days   (default 365 d)

A bucket holds the sum and count (for the average) and the peak, because the
peak is what shows a link that saturated for a minute. Queries pick the finest
tier that still covers the range and re-bucket to at most ~MAX_POINTS points.
Device totals are stored as interface "_total" (sum of physical ports).
Dropped packets per second go in the same table under "drops:<ifname>" (and
"drops:_total"), so they get the same tiers, peaks and retention. The exact
number dropped between two polls goes under "dropn:<ifname>", written only
when it isn't zero (so it costs next to nothing); summing those answers "how
many in the last hour" without estimating from rates across restarts.
"""
import os
import sqlite3
import threading
import time

TIERS = {0: 0, 1: 300, 2: 3600}          # tier -> bucket seconds (0 = as polled)
MAX_POINTS = 800
TOTAL = "_total"
DROPS = "drops:"                          # prefix: dropped packets/s, not bits/s
DROPN = "dropn:"                          # prefix: packets dropped since the poll before

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  tier INTEGER NOT NULL, dev TEXT NOT NULL, ifname TEXT NOT NULL, t INTEGER NOT NULL,
  sum_in REAL NOT NULL, sum_out REAL NOT NULL, n INTEGER NOT NULL,
  max_in REAL NOT NULL, max_out REAL NOT NULL,
  PRIMARY KEY (tier, dev, ifname, t)) WITHOUT ROWID;
"""
UPSERT = """
INSERT INTO samples (tier, dev, ifname, t, sum_in, sum_out, n, max_in, max_out)
VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
ON CONFLICT (tier, dev, ifname, t) DO UPDATE SET
  sum_in = sum_in + excluded.sum_in, sum_out = sum_out + excluded.sum_out,
  n = n + 1, max_in = max(max_in, excluded.max_in), max_out = max(max_out, excluded.max_out)
"""


def _rounder(ifname):
    """bits/s are whole numbers; drops/s keep decimals (0.3/s matters)."""
    return (lambda v: round(v, 3)) if str(ifname).startswith(DROPS) else round


class History:
    def __init__(self, path, retention=None):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self.retention = {"raw_hours": 48, "min5_days": 30, "hour_days": 365,
                          **(retention or {})}
        self._pruned = 0.0

    def record(self, dev, result):
        """Store one poll's live rates (traffic.TrafficTracker.ingest result).
        Rates that are only the device's own average aren't stored."""
        t = int(result["ts"])
        rows = []
        tin = tout = 0
        live_phys = 0
        din = dout = 0.0
        drop_phys = 0
        for i in result["interfaces"]:
            if i.get("in_dps") is not None or i.get("out_dps") is not None:
                di, do = float(i.get("in_dps") or 0), float(i.get("out_dps") or 0)
                rows.append((DROPS + i["name"], di, do))
                ni, no = i.get("in_drops_delta") or 0, i.get("out_drops_delta") or 0
                if ni or no:
                    rows.append((DROPN + i["name"], float(ni), float(no)))
                if not i.get("logical"):
                    din, dout, drop_phys = din + di, dout + do, drop_phys + 1
            if i.get("rate_src") != "live":
                continue
            vi, vo = float(i["in_bps"] or 0), float(i["out_bps"] or 0)
            rows.append((i["name"], vi, vo))
            if not i.get("logical"):
                tin, tout, live_phys = tin + vi, tout + vo, live_phys + 1
        if not rows:
            return 0
        if live_phys:
            rows.append((TOTAL, tin, tout))
        if drop_phys:
            rows.append((DROPS + TOTAL, din, dout))
        params = []
        for tier, step in TIERS.items():
            b = t - t % step if step else t
            params += [(tier, dev, name, b, vi, vo, vi, vo) for name, vi, vo in rows]
        with self._lock, self._db:
            self._db.executemany(UPSERT, params)
        return len(rows)

    def prune(self, force=False):
        """Drop rows past each tier's retention (at most every 10 minutes)."""
        now = time.time()
        if not force and now - self._pruned < 600:
            return
        self._pruned = now
        r = self.retention
        cut = {0: now - r["raw_hours"] * 3600, 1: now - r["min5_days"] * 86400,
               2: now - r["hour_days"] * 86400}
        with self._lock, self._db:
            for tier, c in cut.items():
                self._db.execute("DELETE FROM samples WHERE tier = ? AND t < ?", (tier, int(c)))

    def _tier_for(self, span):
        r = self.retention
        if span <= min(12 * 3600, r["raw_hours"] * 3600):
            return 0
        if span <= min(7 * 86400, r["min5_days"] * 86400):
            return 1
        return 2

    def query(self, dev, ifname, start, end):
        """One interface (or TOTAL): -> (step, [[t, in_avg, out_avg, in_max, out_max]])."""
        tier = self._tier_for(end - start)
        step = self._step(tier, end - start)
        with self._lock:
            rows = self._db.execute(
                """SELECT t - t % ?, SUM(sum_in) / SUM(n), SUM(sum_out) / SUM(n),
                          MAX(max_in), MAX(max_out)
                   FROM samples WHERE tier = ? AND dev = ? AND ifname = ? AND t >= ? AND t <= ?
                   GROUP BY 1 ORDER BY 1""",
                (step, tier, dev, ifname, int(start), int(end))).fetchall()
        r = _rounder(ifname)
        return step, [[t, r(a), r(b), r(c), r(d)] for t, a, b, c, d in rows]

    def query_total(self, devs, start, end, total=TOTAL):
        """Sum of several devices' totals: -> (step, [[t, in, out]]). Each
        device is averaged within a bucket first, then the devices summed.
        total: TOTAL (traffic) or DROPS + TOTAL (dropped packets/s)."""
        if not devs:
            return 60, []
        tier = self._tier_for(end - start)
        step = self._step(tier, end - start)
        marks = ",".join("?" * len(devs))
        with self._lock:
            rows = self._db.execute(
                f"""SELECT b, SUM(ai), SUM(ao) FROM (
                      SELECT dev, t - t % ? AS b, SUM(sum_in) / SUM(n) AS ai,
                             SUM(sum_out) / SUM(n) AS ao
                      FROM samples WHERE tier = ? AND ifname = ? AND dev IN ({marks})
                        AND t >= ? AND t <= ?
                      GROUP BY dev, b)
                    GROUP BY b ORDER BY b""",
                (step, tier, total, *devs, int(start), int(end))).fetchall()
        r = _rounder(total)
        return step, [[t, r(a), r(b)] for t, a, b in rows]

    def recent_drops(self, devs, since, until=None):
        """Every port that dropped packets since `since`, from the raw tier:
        -> [{dev, if, count, peak_in, peak_out, last}], most drops first.
        count is exact: the sum of the per-poll "dropn:" counts."""
        if not devs:
            return []
        until = until or time.time()
        marks = ",".join("?" * len(devs))
        # "dropn:" < name < "dropn;" — a range on the primary key, no LIKE scan
        with self._lock:
            rows = self._db.execute(
                f"""SELECT dev, ifname, SUM(sum_in) + SUM(sum_out), MAX(t) FROM samples
                    WHERE tier = 0 AND dev IN ({marks}) AND ifname > ? AND ifname < ?
                      AND t >= ? AND t <= ?
                    GROUP BY dev, ifname""",
                (*devs, DROPN, "dropn;", int(since), int(until))).fetchall()
            out = []
            for dev, ifname, count, last in rows:
                name = ifname[len(DROPN):]
                pin, pout = self._db.execute(
                    """SELECT MAX(max_in), MAX(max_out) FROM samples
                       WHERE tier = 0 AND dev = ? AND ifname = ? AND t >= ? AND t <= ?""",
                    (dev, DROPS + name, int(since), int(until))).fetchone()
                out.append({"dev": dev, "if": name, "count": int(count), "last": last,
                            "peak_in": round(pin or 0, 3), "peak_out": round(pout or 0, 3)})
        return sorted(out, key=lambda r: (-r["count"], -r["last"]))

    @staticmethod
    def _step(tier, span):
        # never finer than the tier, and at least a minute so devices polled
        # at slightly different moments land in the same bucket
        base = max(TIERS[tier], 60)
        want = span / MAX_POINTS
        return int(max(base, (want // base + (want % base > 0)) * base))

    def close(self):
        with self._lock:
            self._db.close()
