"""Parse `show dialplan number` into a readable call-path result.

IOS lists every dial peer that matches a dialed string, in the order it would
try them (preference, then longest match). We surface the winning peer plus the
also-rans so mis-routes are obvious.
"""
import re


def parse_dialplan(text):
    """Return {matched, digits, peers: [{tag, type, pattern, dest, port,
    target, preference, description, huntstop}]}."""
    peers = []
    cur = None

    def flush():
        nonlocal cur
        if cur and cur.get("tag") is not None:
            peers.append(cur)
        cur = None

    for line in text.splitlines():
        s = line.strip()
        if re.match(r"^(VoiceEncapPeer|VoiceOverIpPeer)\d+", s):
            flush()
            cur = {"tag": None, "type": None, "pattern": None, "port": None,
                   "target": None, "preference": 0, "description": None,
                   "huntstop": False, "incoming_called": None}
            continue
        if cur is None:
            continue
        m = re.search(r"tag = (\d+), destination-pattern = `([^']*)'", s)
        if m:
            cur["tag"] = int(m.group(1))
            cur["pattern"] = m.group(2)
        m = re.search(r"description = `([^']*)'", s)
        if m:
            cur["description"] = m.group(1)
        m = re.search(r"preference=(\d+)", s)
        if m:
            cur["preference"] = int(m.group(1))
        m = re.search(r"type = (\w+), prefix", s)
        if m:
            cur["type"] = m.group(1)
        m = re.search(r"session-target = `([^']*)'", s)
        if m and m.group(1):
            cur["target"] = m.group(1)
        m = re.search(r"voice-port = `([^']*)'", s)
        if m and m.group(1):
            cur["port"] = m.group(1)
        if "huntstop = enabled" in s:
            cur["huntstop"] = True
        m = re.search(r"incoming called-number = `([^']*)'", s)
        if m and m.group(1):
            cur["incoming_called"] = m.group(1)
    flush()

    matched, digits = None, None
    m = re.search(r"Matched:\s*(\S+)\s+Digits:\s*(\d+)", text)
    if m:
        matched, digits = m.group(1), int(m.group(2))
    no_match = "No match" in text or not peers

    # winner: IOS picks the longest/most-specific match first — a variable-
    # length T pattern always loses to a fixed-length one; then preference.
    winner = None
    if peers:
        winner = min(peers, key=lambda p: (
            (p["pattern"] or "").endswith("T"),
            -len(p["pattern"] or ""),
            p["preference"], p["tag"]))
    return {"matched": matched, "digits": digits, "no_match": no_match,
            "peers": peers, "winner_tag": winner["tag"] if winner else None}


def describe_hop(peer):
    """Human phrase for where a matching peer sends the call."""
    if peer["type"] == "pots":
        if peer["port"]:
            return f"POTS port {peer['port']}"
        return "POTS (no port!)"
    if peer["target"]:
        return f"VoIP → {peer['target']}"
    return "VoIP (no session target!)"


def sample_range(a, b, limit=8):
    """Representative numbers across a range for range tracing."""
    a, b = int(a), int(b)
    if b < a:
        a, b = b, a
    span = b - a + 1
    if span <= limit:
        return [str(n) for n in range(a, b + 1)]
    step = span / limit
    return [str(int(a + i * step)) for i in range(limit)]
