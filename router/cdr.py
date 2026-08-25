"""Call-history collection and storage for simulated billing.

We poll `show call history voice` (and `show call active voice` for live calls),
parse the key=value records, and store one row per call leg in SQLite. Legs
sharing a ConnectionId belong to the same call; CallOrigin tells us which side
of the router each leg is (1=originate/outbound leg, 2=answer/inbound leg).
"""
import hashlib
import json
import re
import sqlite3
import threading

# Fields worth keeping from the record dump.
KEEP_FIELDS = [
    "SetupTime", "ConnectTime", "DisconnectTime", "CallDuration",
    "PeerAddress", "PeerId", "DisconnectCause", "DisconnectText",
    "CallOrigin", "ChargedUnits", "InfoType", "CallID", "Port",
    "ConnectionId", "IncomingConnectionId", "RemoteIPAddress",
    "SessionProtocol", "CodecBytes", "CoderTypeRate",
    "TransmitPackets", "ReceivePackets",
    "OriginalCallingNumber", "OriginalCalledNumber",
    "TranslatedCallingNumber", "TranslatedCalledNumber",
]

DURATION_RE = re.compile(r"(\d+):(\d+):(\d+)")


def parse_call_records(text):
    """Split `show call history voice` output into per-leg dicts."""
    legs = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("GENERIC:"):
            if current:
                legs.append(current)
            current = {}
            continue
        if current is None:
            continue
        if re.match(r"^(TELE|H323|SIP|VOIP|MODEM|LineNumber)\b", line):
            # section marker inside the same leg record — keep collecting
            pass
        m = re.match(r"^([A-Za-z][A-Za-z0-9_]*)=(.*)$", line)
        if m and m.group(1) in KEEP_FIELDS:
            key, val = m.group(1), m.group(2).strip()
            # first section wins for duplicated keys (GENERIC before TELE/H323)
            current.setdefault(key, val)
            continue
        # ConnectionId / IncomingConnectionId print as `Name[0x.. 0x..]` —
        # no '=' — which is why they went uncaptured for so long. They are
        # the only join key linking the legs of one call.
        m = re.match(r"^(ConnectionId|IncomingConnectionId)\s*\[(.*)\]", line)
        if m:
            current.setdefault(m.group(1), m.group(2).strip())
    if current:
        legs.append(current)
    return [l for l in legs if l.get("SetupTime") or l.get("CallID")]


def duration_seconds(leg):
    d = leg.get("CallDuration", "")
    m = DURATION_RE.search(d)
    if m:
        h, mi, s = (int(x) for x in m.groups())
        return h * 3600 + mi * 60 + s
    # fall back to Connect/Disconnect ms tick counters
    try:
        ct = float(leg.get("ConnectTime", "").split()[0])
        dt = float(leg.get("DisconnectTime", "").split()[0])
        if dt >= ct > 0:
            return int((dt - ct) / 1000)
    except (ValueError, IndexError):
        pass
    return 0


def time_is_set(s):
    """True only if an IOS timestamp string represents a real moment.
    Unanswered legs carry '0 ms' tick counters or '*'-prefixed (unsynced,
    never-set) timestamps."""
    s = (s or "").strip()
    if not s or s.startswith("*"):
        return False
    m = re.match(r"^(\d+)(?:\s*ms)?$", s.split()[0].rstrip("."))
    if m:
        return int(m.group(1)) > 0
    return True


def conn_norm(s):
    """Normalize a ConnectionId to bare hex so the same GUID always compares
    equal regardless of 0x/bracket/spacing formatting."""
    h = re.sub(r"[^0-9A-Fa-f]", "", s or "").lower()
    return h if h.strip("0") else ""     # all-zero GUID = no id


def group_id_for(leg):
    """All legs of one end-to-end call share the incoming leg's
    ConnectionId: the incoming leg carries it as its own, every outgoing
    leg points back to it via IncomingConnectionId."""
    return (conn_norm(leg.get("IncomingConnectionId"))
            or conn_norm(leg.get("ConnectionId")))


def leg_key(leg):
    """Stable dedupe key for a leg across repeated polls."""
    basis = "|".join(str(leg.get(k, "")) for k in
                     ("ConnectionId", "CallOrigin", "SetupTime", "CallID",
                      "PeerAddress", "Port"))
    return hashlib.sha1(basis.encode()).hexdigest()[:20]


class CdrStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        con = self._con()
        con.execute("""CREATE TABLE IF NOT EXISTS legs (
            key TEXT PRIMARY KEY,
            connection_id TEXT,
            call_origin TEXT,
            peer_address TEXT,
            port TEXT,
            setup_time TEXT,
            connect_time TEXT,
            disconnect_time TEXT,
            duration_sec INTEGER,
            disconnect_text TEXT,
            info_type TEXT,
            collected_at TEXT DEFAULT (datetime('now','localtime')),
            raw JSON
        )""")
        try:  # migration: the cross-leg join key (see group_id_for)
            con.execute("ALTER TABLE legs ADD COLUMN group_id TEXT")
        except sqlite3.OperationalError:
            pass
        con.commit()
        con.close()

    def _con(self):
        return sqlite3.connect(self.path)

    def ingest(self, legs):
        """Insert new legs; returns number of newly added rows."""
        added = 0
        with self.lock:
            con = self._con()
            for leg in legs:
                key = leg_key(leg)
                try:
                    con.execute(
                        "INSERT INTO legs (key, connection_id, group_id, "
                        "call_origin, peer_address, port, setup_time, "
                        "connect_time, disconnect_time, duration_sec, "
                        "disconnect_text, info_type, raw) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (key, leg.get("ConnectionId", ""), group_id_for(leg),
                         leg.get("CallOrigin", ""), leg.get("PeerAddress", ""),
                         leg.get("Port", ""), leg.get("SetupTime", ""),
                         leg.get("ConnectTime", ""), leg.get("DisconnectTime", ""),
                         duration_seconds(leg), leg.get("DisconnectText", ""),
                         leg.get("InfoType", ""), json.dumps(leg)))
                    added += 1
                except sqlite3.IntegrityError:
                    pass  # already collected
            con.commit()
            con.close()
        return added

    def calls(self, rate_per_minute=0.10, minimum_sec=0):
        """Group legs into calls and attach a simulated charge."""
        with self.lock:
            con = self._con()
            con.row_factory = sqlite3.Row
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM legs ORDER BY collected_at DESC, setup_time DESC")]
            con.close()

        groups = {}
        order = []
        for r in rows:
            # legs of one call share group_id (the incoming leg's
            # ConnectionId); rows from before that was parsed fall back to
            # standing alone, exactly as they always did
            gid = r["group_id"] or r["connection_id"] or r["key"]
            if gid not in groups:
                groups[gid] = []
                order.append(gid)
            groups[gid].append(r)

        calls = []
        for gid in order:
            legs = groups[gid]
            raws = [json.loads(l["raw"] or "{}") for l in legs]
            # The CALLER is whoever started it — same on every leg, so any
            # authoritative field will do. The CALLED number is best read
            # off an OUTGOING leg (CallOrigin=1) *after* translation: on an
            # inbound-DID call the incoming leg says the DID was called,
            # the outgoing leg knows which extension actually rang.
            caller = called = ""
            for raw in raws:
                for f in ("OriginalCallingNumber", "TranslatedCallingNumber"):
                    if not caller and raw.get(f):
                        caller = raw[f]
            out_raws = [raw for l, raw in zip(legs, raws)
                        if l["call_origin"] == "1"]
            for f in ("TranslatedCalledNumber", "OriginalCalledNumber"):
                for raw in out_raws:
                    if not called and raw.get(f):
                        called = raw[f]
            for f in ("TranslatedCalledNumber", "OriginalCalledNumber"):
                for raw in raws:
                    if not called and raw.get(f):
                        called = raw[f]
            if not caller:
                caller = next((l["peer_address"] for l in legs
                               if l["call_origin"] == "2" and l["peer_address"]), "")
            if not called:
                called = next((l["peer_address"] for l in legs
                               if l["call_origin"] == "1" and l["peer_address"]), "")
            if not caller and legs:
                caller = legs[-1]["peer_address"]
            if not called and legs:
                called = legs[0]["peer_address"]
            # a lone leg can't tell us both ends — don't fake a mirror image
            if len(legs) == 1 and caller == called:
                if legs[0]["call_origin"] == "1":
                    caller = ""
                else:
                    called = ""
            dur = max((l["duration_sec"] or 0) for l in legs)
            # off-hook-and-hang-up noise: no number ever dialed, nothing
            # answered — not a call, don't record it
            if not called and dur == 0:
                continue
            # billed only if the far end really answered: a genuine connect
            # timestamp, or nonzero conversation time
            answered = dur > 0 or any(time_is_set(l["connect_time"])
                                      for l in legs)
            billable_min = max((dur + 59) // 60, 1) if (answered and dur >= minimum_sec) else 0
            # SetupTime is a router-uptime tick counter, useless on paper —
            # show the collection wall-clock instead when that's all we have
            setup = legs[-1]["setup_time"]
            when = setup
            if re.match(r"^\d+\s*ms$", (setup or "").strip()):
                when = min(l["collected_at"] for l in legs)
            calls.append({
                "connection_id": gid,
                "caller": caller, "called": called,
                "when": when,
                "setup_time": legs[-1]["setup_time"],
                "disconnect_time": legs[0]["disconnect_time"],
                "duration_sec": dur,
                "answered": answered,
                "disconnect_text": legs[0]["disconnect_text"],
                "ports": sorted({l["port"] for l in legs if l["port"]}),
                "legs": len(legs),
                "billable_minutes": billable_min,
                "charge": round(billable_min * rate_per_minute, 2),
                "collected_at": legs[0]["collected_at"],
            })
        return calls

    def clear(self):
        with self.lock:
            con = self._con()
            con.execute("DELETE FROM legs")
            con.commit()
            con.close()

    def bills_text(self, numbers, rate_per_minute=0.10, minimum_sec=0,
                   company="N9TAX TELEPHONE COMPANY",
                   title="STATEMENT OF CHARGES", names=None,
                   include_unanswered=False):
        """Formatted, printable text bills — one page per subscriber number,
        separated by form feeds. `numbers` is a list of exact numbers;
        `names` maps number -> recipient display name."""
        all_calls = self.calls(rate_per_minute, minimum_sec)
        names = names or {}
        pages = []
        for number in numbers:
            calls = [c for c in all_calls if c["caller"] == number]
            if not include_unanswered:
                calls = [c for c in calls if c["answered"]]
            if not calls and len(numbers) > 1:
                continue
            w = 72
            lines = []
            lines.append("=" * w)
            lines.append(company.center(w))
            lines.append(title.center(w))
            lines.append("=" * w)
            if names.get(number):
                lines.append(f"  Billed to:        {names[number][:52]}")
            lines.append(f"  Service for line: {number}")
            lines.append(f"  Rate: ${rate_per_minute:.2f}/minute (rounded up)")
            lines.append("-" * w)
            lines.append(f"  {'DATE/TIME':<24} {'CALLING':<11} {'CALLED':<14} "
                         f"{'MIN:SEC':>7} {'CHARGE':>9}")
            lines.append("-" * w)
            total = 0.0
            for c in sorted(calls, key=lambda x: x.get("when") or x["setup_time"]):
                dur = f"{c['duration_sec'] // 60}:{c['duration_sec'] % 60:02d}"
                when = (c.get("when") or c["setup_time"] or "")[:24]
                lines.append(f"  {when:<24} {c['caller'] or '?':<11} "
                             f"{(c['called'] or '?')[:14]:<14} "
                             f"{dur:>7} {'$%.2f' % c['charge']:>9}")
                total += c["charge"]
            lines.append("-" * w)
            lines.append(f"  {'TOTAL — ' + str(len(calls)) + ' call(s)':<54}"
                         f"{'$%.2f' % total:>16}")
            lines.append("=" * w)
            lines.append("  All charges are simulated. No payment is due.")
            lines.append("  Thank you for choosing " + company.title() + ".")
            pages.append("\n".join(lines) + "\n")
        if not pages:
            return "No billable calls found for the requested number(s).\n"
        return "\f\n".join(pages)

    def export_csv(self, rate_per_minute=0.10):
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["caller", "called", "setup_time", "disconnect_time",
                    "duration_sec", "answered", "billable_minutes", "charge",
                    "disconnect_reason", "ports"])
        for c in self.calls(rate_per_minute):
            w.writerow([c["caller"], c["called"], c["setup_time"],
                        c["disconnect_time"], c["duration_sec"], c["answered"],
                        c["billable_minutes"], f'{c["charge"]:.2f}',
                        c["disconnect_text"], " ".join(c["ports"])])
        return buf.getvalue()
