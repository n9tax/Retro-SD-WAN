"""Live trunk occupancy: which call is on which timeslot.

Two show commands per poll:
- `show isdn service` — the authoritative per-channel busy map for the
  PRI (channel state 2 = busy), including which timeslots are actually
  in the trunk group (service state 0 = in-service B channels).
- `show call active voice brief` — every active call leg with its
  peer id, direction, remote number, duration, and for telephony legs
  the voice port plus `[channel_id]`, which for a PRI is the timeslot.

Legs that share the brief's ID column are two halves of the same call,
so the Answer leg's address is the calling number and the Originate
leg's is the called number.
"""
import re

ISDN_PORT_RE = re.compile(r"ISDN (\S+), Channel")
_ROW_RE = re.compile(r"^(Channel|State)\s*:\s*([\d ]+)$")

# '11A2 : 233 3418430ms.1 +2180 pid:900 Answer 3200 active'
# The Tele line's bracket is richer than the format legend admits: real
# 15.0 output prints [0/3/0.18] (controller.timeslot), not a bare [18].
_TELE_RE = re.compile(r"Tele (\S+?):?\s+\((\d+)\)(?:\s+\[([\d/.]+)\])?")
_IP_RE = re.compile(r"^\s*IP\s+(\d+\.\d+\.\d+\.\d+):(\d+)")
_DUR_RE = re.compile(r"dur (\d+:\d+:\d+)")


def parse_isdn_service(text):
    """-> {port, channels: {ts: {busy, in_service}}} for the first PRI."""
    port = None
    channels = {}
    chan_row = None
    rows = []          # (label-index) pairs of state rows, in order
    for line in (text or "").replace("\r", "").splitlines():
        m = ISDN_PORT_RE.search(line)
        if m and not port:
            # 'Se0/3/0:23' -> '0/3/0:23' to match voice-port spelling
            port = re.sub(r"^[A-Za-z]+", "", m.group(1))
        s = line.strip()
        if s.startswith("Channel :"):
            chan_row = s.split(":", 1)[1].split()
        elif s.startswith("State") and chan_row:
            rows.append(s.split(":", 1)[1].split())
    # rows[0] = channel state, rows[1] = service state (same column order);
    # the printed channel digits wrap (…9 0 1 2…) so use position instead
    if chan_row and rows:
        for idx in range(len(chan_row)):
            ts = idx + 1
            state = rows[0][idx] if idx < len(rows[0]) else "3"
            svc = rows[1][idx] if len(rows) > 1 and idx < len(rows[1]) else "9"
            channels[ts] = {"busy": state == "2", "state": state,
                            "in_service": svc == "0"}
    return {"port": port, "channels": channels}


def parse_active_brief(text):
    """-> [{id, callid, pid, dir, addr, state, dur, tele_port, ts, ip}]"""
    legs = []
    cur = None
    for raw in (text or "").replace("\r", "").splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s or s.startswith(("<ID>", "dur hh:mm", "Telephony call-legs",
                                  "SIP call-legs", "H323", "Call agent",
                                  "SCCP", "Multicast", "Total call-legs")):
            continue
        toks = s.split()
        pid_i = next((i for i, t in enumerate(toks)
                      if t.startswith("pid:")), None)
        if pid_i is not None and len(toks) > pid_i + 2 \
                and toks[pid_i + 1] in ("Answer", "Originate"):
            addr_toks = toks[pid_i + 2:-1]
            cur = {
                "id": toks[0],
                "callid": toks[2] if toks[1] == ":" else
                          (toks[1].lstrip(":") or toks[2]),
                "pid": int(toks[pid_i].split(":")[1] or 0),
                "dir": toks[pid_i + 1],
                "addr": " ".join(addr_toks).strip() or None,
                "state": toks[-1],
                "dur": None, "tele_port": None, "ts": None, "ip": None,
            }
            legs.append(cur)
            continue
        if cur is None:
            continue
        d = _DUR_RE.search(s)
        if d:
            cur["dur"] = d.group(1)
        t = _TELE_RE.search(s)
        if t:
            cur["tele_port"] = t.group(1)
            ch = t.group(3)
            # '[0/3/0.18]' or plain '[18]' — timeslot is the last piece; an
            # analog port has none ('[0/0/0]')
            last = ch.rsplit(".", 1)[-1] if ch else ""
            if last.isdigit():
                cur["ts"] = int(last)
            elif "." in t.group(1).split(":")[-1]:
                # port spelled 0/3/0:23.18 — suffix is the timeslot
                cur["ts"] = int(t.group(1).rsplit(".", 1)[1])
        m = _IP_RE.match(line)
        if m:
            cur["ip"] = f"{m.group(1)}:{m.group(2)}"
    return legs


def assemble(legs, pri_port=None):
    """Group legs into calls and map them onto PRI timeslots.

    -> {calls: [...], slots: {ts: call}} where each call is
    {calling, called, dur, state, legs:[{dir, addr, port, ip, pid}]}.
    """
    byid = {}
    for l in legs:
        byid.setdefault(l["id"], []).append(l)
    calls = []
    slots = {}
    for cid, group in byid.items():
        answer = next((l for l in group if l["dir"] == "Answer"), None)
        orig = next((l for l in group if l["dir"] == "Originate"), None)
        call = {
            "id": cid,
            "calling": answer["addr"] if answer else None,
            "called": orig["addr"] if orig else None,
            "dur": max((l["dur"] for l in group if l["dur"]), default=None),
            "state": group[0]["state"],
            "legs": [{"dir": l["dir"], "addr": l["addr"], "pid": l["pid"],
                      "port": l["tele_port"], "ip": l["ip"], "ts": l["ts"]}
                     for l in group],
        }
        for l in group:
            on_pri = l["ts"] is not None and (
                pri_port is None
                or (l["tele_port"] or "").startswith(pri_port))
            if on_pri:
                call["trunk_ts"] = l["ts"]
                # inbound if the trunk side is where the call was answered
                call["trunk_dir"] = ("in" if l["dir"] == "Answer"
                                     else "out")
                slots[l["ts"]] = call
        calls.append(call)
    return {"calls": calls, "slots": slots}
