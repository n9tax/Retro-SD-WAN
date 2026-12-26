"""Circuit IDs, the way a phone company names facilities:

    101/T1/BELL/INTL     number / type / one end / other end

The number is what identifies a circuit: unique, and never handed out twice.
The rest is written from short codes for each router or outside system, in
alphabetical order, so renaming an end changes how every ID reads and breaks
nothing. Ports are kept beside the ID, not in it, because cables move.

What rides on a T1 shares its number: 101/PRI/... and 101/PPP/... are the
voice and data channels of 101/T1/....

A circuit: {num, type, a: {place, port}, z: {place, port}, note}
A place: "dev:<device id>" or "sys:<outside system id>".
"""
import re

from .generate import ValidationError

TYPES = {"T1": 100, "SIP": 200, "ETH": 300, "OTHER": 400}     # first number of each
RIDES = ("PRI", "CAS", "PPP", "HDLC", "FR", "DATA")
ID_RE = re.compile(r"(?<![\w/])(\d{3,5})/([A-Z0-9]{2,5})/([A-Z0-9-]{1,12})/([A-Z0-9-]{1,12})(?![\w/-])")
CODE_RE = re.compile(r"[A-Z0-9-]{1,12}")


def default_code(name):
    """A stand-in until the user picks one: 'n9taxbell_rt (2851)' -> N9TAXBELL"""
    words = re.findall(r"[A-Z0-9]+", (name or "").upper())
    return (words[0] if words else "END")[:12]


def all_codes(places, chosen):
    """{place: code} for every place, never the same one twice."""
    out, used = {}, set()
    for p in sorted(places, key=lambda p: not (chosen or {}).get(p)):
        code = base = (chosen or {}).get(p) or default_code(places[p])
        n = 2
        while code in used:
            code, n = f"{base[:10]}{n}", n + 1
        used.add(code)
        out[p] = code
    return out


def circuit_id(c, codes, kind=None):
    ends = sorted(codes.get(c[e]["place"], "?") for e in "az")
    return f"{c['num']}/{kind or c['type']}/{ends[0]}/{ends[1]}"


def next_number(kind, used):
    """101, 102, ... 199, then 1101, 1102, ..."""
    base, n = TYPES[kind], TYPES[kind] + 1
    while n in used:
        n += 1
        if n == base + 100:
            base += 1000
            n = base + 1
    return n


def clean_port(kind, port):
    port = str(port or "").strip()
    if kind == "T1":                       # the whole T1, not one of its channels
        port = re.sub(r"(?i)^(controller\s+)?(t1|e1|serial|se)\s*(?=\d)", "", port).split(":")[0]
    if port and not re.fullmatch(r"[\w/.:-]+( ?[\w/.:-]+)?", port):
        raise ValidationError(f"can't read the port {port!r}")
    return port[:40]


def clean(items, places, retired=()):
    """Check a list from the browser. -> circuits in number order"""
    out, taken = [], {}
    used = {int(x["num"]) for x in items if str(x.get("num") or "").isdigit()} | set(retired)
    for x in items:
        kind = str(x.get("type") or "T1").upper()
        if kind not in TYPES:
            raise ValidationError(f"unknown circuit type {kind!r}")
        num = str(x.get("num") or "").strip()
        if num:
            if not re.fullmatch(r"[1-9]\d{2,4}", num):
                raise ValidationError(f"circuit number {num!r} should be 3 to 5 digits")
            num = int(num)
        else:
            num = next_number(kind, used)
            used.add(num)
        if num in {c["num"] for c in out}:
            raise ValidationError(f"circuit number {num} is used twice")
        c = {"num": num, "type": kind, "note": str(x.get("note") or "").strip()[:120]}
        for e in "az":
            end = x.get(e) or {}
            place = str(end.get("place") or "")
            if place not in places:
                raise ValidationError(f"circuit {num}: pick what is at both ends")
            c[e] = {"place": place, "port": clean_port(kind, end.get("port"))}
            if kind == "T1" and place.startswith("dev:") and not c[e]["port"]:
                raise ValidationError(f"circuit {num}: which T1 port on {places[place]}?")
            key = (place, c[e]["port"])
            if place.startswith("dev:") and kind in ("T1", "ETH") and key[1]:
                if key in taken:
                    raise ValidationError(f"{places[place]} port {key[1]} is on circuits "
                                          f"{taken[key]} and {num}" if taken[key] != num else
                                          f"circuit {num} has the same port at both ends")
                taken[key] = num
        if kind != "T1" and c["a"]["place"] == c["z"]["place"]:
            raise ValidationError(f"circuit {num} has the same place at both ends")
        if c["a"]["place"].startswith("sys:") and c["z"]["place"].startswith("sys:"):
            raise ValidationError(f"circuit {num}: at least one end has to be one of your devices")
        out.append(c)
    return sorted(out, key=lambda c: c["num"])


# ---------------- what the routers say ----------------

def _controller(node, port):
    return next((c for c in node.parsed["controllers"] if c["id"] == port), None)


def _iface(node, name):
    want = name.lower().replace(" ", "")
    return next((i for i in node.parsed["interfaces"] if i["name"].lower() == want), None)


def _desc(block):
    d = block.get("description")
    if d is None:
        d = next((l.split(None, 1)[1] for l in block["raw_lines"]
                  if l.startswith("description ")), None)
    return d or ""


def voice_ports(node, port):
    return [p for p in node.ports if p.startswith(port + ":")]


def services(node, port):
    """What rides on a T1: [{type, slots, iface}]"""
    c = _controller(node, port)
    out = []
    if not c:
        return out
    for g in c["channel_groups"]:
        name = f"Serial{port}:{g['id']}"
        enc = ((_iface(node, name) or {}).get("encapsulation") or "hdlc").split()[0]
        out.append({"type": {"ppp": "PPP", "hdlc": "HDLC", "frame-relay": "FR"}.get(enc, "DATA"),
                    "slots": g["timeslots"], "iface": name})
    if c["pri_group"]:
        d = 15 if c["type"] == "E1" else 23
        out.append({"type": "PRI", "slots": c["pri_group"]["timeslots"], "iface": f"Serial{port}:{d}"})
    for g in c["ds0_groups"]:
        out.append({"type": "CAS", "slots": g["timeslots"], "iface": None})
    return out


def found(nodes, codes, systems, known):
    """Circuits written in T1 descriptions but not in the list yet. Two
    routers with the same number are the two ends of one cable; a single one
    works when its ID names an outside system."""
    seen = {}
    for n in nodes:
        for c in n.parsed["controllers"]:
            m = ID_RE.search(_desc(c))
            if m and int(m.group(1)) not in known:
                seen.setdefault(int(m.group(1)), []).append(
                    ({"place": f"dev:{n.id}", "port": c["id"]}, m.groups()[2:]))
    by_code = {codes[p]: p for p in systems if p in codes}
    out = []
    for num, ends in sorted(seen.items()):
        if len(ends) == 2:
            a, z = ends[0][0], ends[1][0]
        elif len(ends) == 1 and any(x in by_code for x in ends[0][1]):
            a = ends[0][0]
            z = {"place": next(by_code[x] for x in ends[0][1] if x in by_code), "port": ""}
        else:
            continue
        out.append({"num": num, "type": "T1", "a": a, "z": z, "note": ""})
    return out


def trunks(circuits, nodes):
    """The T1 circuits as the audit wants them:
    {"dev|voice port": "dev|voice port" or "sys:<id>"}"""
    by = {f"dev:{n.id}": n for n in nodes}
    out = {}
    for c in circuits:
        if c["type"] != "T1":
            continue
        for e, f in ("az", "za"):
            node, far = by.get(c[e]["place"]), c[f]
            if not node:
                continue
            for p in voice_ports(node, c[e]["port"]):
                me = f"{node.id}|{p}"
                if far["place"].startswith("sys:"):
                    out[me] = far["place"]
                    continue
                other = by.get(far["place"])
                ports = voice_ports(other, far["port"]) if other else []
                same = f"{far['port']}:{p.split(':')[1]}"
                there = same if same in ports or len(ports) != 1 else ports[0]
                out[me] = f"{far['place'][4:]}|{there}"
    return out


def names(circuits):
    """For the audit's wording: ({(dev, T1 port): num}, {{place, place}: num})"""
    ports, pairs = {}, {}
    for c in circuits:
        for e in "az":
            if c["type"] == "T1" and c[e]["place"].startswith("dev:"):
                ports[(c[e]["place"][4:], c[e]["port"])] = c["num"]
        if c["type"] == "SIP":
            pairs[frozenset((c["a"]["place"], c["z"]["place"]))] = c["num"]
    return ports, pairs


def parse_int_desc(text):
    """`show interfaces description` -> {short name: 'up' | 'down'}"""
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*([A-Za-z]+[\d/.:]+)\s+(admin down|up|down)\s+(up|down)\b", line)
        if m:
            out[m.group(1).lower()] = "up" if m.group(2) == m.group(3) == "up" else "down"
    return out


def _int_state(node, name):
    """Interface state by its full name; IOS lists it shortened (Se0/2/0:1)."""
    m = re.match(r"([A-Za-z-]+)\s*([\d/.:]+)$", name or "")
    for short, state in (node.live.get("ints") or {}).items() if m else ():
        s = re.match(r"([a-z-]+)([\d/.:]+)$", short)
        if s and s.group(2) == m.group(2) and m.group(1).lower().startswith(s.group(1)):
            return state
    return None


# ---------------- labels ----------------

SPARE = "spare, no cable"
_TO_RE = re.compile(ID_RE.pattern + r" to [^|]*(\||$)")     # what _label wrote before


def _rest(old, to=False):
    """What a description says besides our own words."""
    if to:
        old = _TO_RE.sub("", old)
        old = "" if old.strip() == SPARE else old
    return " ".join(ID_RE.sub("", old).split()).strip(" -|")


def _label(old, cid, limit, to=""):
    """The ID in front, then where the cable goes, then whatever else the
    description said: 101/T1/BELL/INTL to BELL T1 0/3/0 | road case"""
    rest = _rest(old, bool(to))
    if to:
        cid, rest = f"{cid} to {to.replace('|', '/')}", f"| {rest}" if rest else ""
    return f"{cid} {rest}".strip()[:limit].rstrip(" |")


def labels(node, c, end, codes, resolve, places=None):
    """[{header, want, have, ok, peer}] for one end of a circuit: the T1 or
    interface, what rides on it, and the dial peers that use it. With the
    names of the places, a T1 also says which port it is plugged into."""
    port, out = c[end]["port"], []
    other = c["z" if end == "a" else "a"]
    far, to = other["place"], ""
    if places and c["type"] == "T1":
        to = places.get(far, "?")
        if other["port"]:
            to += (" T1 " if far.startswith("dev:") else " ") + other["port"]

    def add(header, block, kind, limit):
        have, peer = _desc(block), header.startswith("dial-peer")
        cid = circuit_id(c, codes, kind)
        want = _label(have, cid, limit, "" if peer else to)
        out.append({"header": header, "have": have, "want": want, "peer": peer,
                    "ok": cid in have if peer or not to else have == want})
    voice, peers = None, []
    if c["type"] == "T1":
        ctl = _controller(node, port)
        if ctl:
            add(f"controller {ctl['type']} {port}", ctl, "T1", 80)
        for s in services(node, port):
            i = s["iface"] and _iface(node, s["iface"])
            if i:
                add(f"interface {i['name']}", i, s["type"], 200)
            if s["type"] in ("PRI", "CAS"):
                voice = s["type"]
        peers = [d for d in node.parsed["dial_peers"] if d["port"] and
                 d["port"].startswith(port + ":")] if voice else []
    elif c["type"] == "ETH" and port and _iface(node, port):
        i = _iface(node, port)
        add(f"interface {i['name']}", i, None, 200)
    elif c["type"] == "SIP":
        voice = "SIP"
        peers = [d for d in node.parsed["dial_peers"] if d["session_target"]
                 and resolve(node, d["session_target"]) == far]
    for d in peers:
        if not 899 <= d["tag"] <= 999:          # the dial plan rewrites its own
            add(f"dial-peer voice {d['tag']} {d['kind']}", d, voice, 64)
    return out


def spares(node, used):
    """The same for T1s on no circuit: spare, unless something is up on them
    or someone wrote a description. `used`: the ports that are on one."""
    out = []
    for ctl in node.parsed["controllers"]:
        port, isdn = ctl["id"], node.live.get("isdn") or {}
        states = [("down" if node.trunk_down(p) else "up") for p in voice_ports(node, port) if p in isdn]
        blocks = [(f"controller {ctl['type']} {port}", ctl)]
        for s in services(node, port):
            i = s["iface"] and _iface(node, s["iface"])
            if i:
                blocks.append((f"interface {i['name']}", i))
                states.append(_int_state(node, i["name"]) if s["type"] not in ("PRI", "CAS") else None)
        states = [x for x in states if x]
        if port in used or "up" in states or (len(blocks) > 1 and not states):
            continue
        said = next((r for _, b in blocks if (r := _rest(_desc(b), True))), None)
        for header, b in blocks:
            have = _desc(b)
            want = _rest(have, True) or said or SPARE
            out.append({"header": header, "have": have, "want": want, "peer": False, "ok": have == want})
    return out


def label_commands(items, peers=True):
    out = []
    for i in items:
        if not i["ok"] and (peers or not i["peer"]):
            out += [i["header"], f" description {i['want']}", "exit"]
    return out


def rows(circuits, nodes, places, codes, resolve, listed=()):
    """Everything the page shows about each circuit."""
    by = {f"dev:{n.id}": n for n in nodes}
    out = []
    for c in circuits:
        row = {**c, "id": circuit_id(c, codes), "found": c["num"] not in listed, "rides": [],
               "problems": [], "labels": {"ok": 0, "all": 0}, "up": None}
        states = []
        for e in "az":
            node, port = by.get(c[e]["place"]), c[e]["port"]
            if not node:
                continue
            for l in labels(node, c, e, codes, resolve, places):
                if l["peer"] and c["type"] == "T1":      # only on request
                    continue
                row["labels"]["all"] += 1
                row["labels"]["ok"] += l["ok"]
            if c["type"] == "T1":
                if not _controller(node, port):
                    row["problems"].append(f"{places[c[e]['place']]} has no T1 port {port}")
                for s in services(node, port):
                    state = _int_state(node, s["iface"])
                    vp = next((p for p in voice_ports(node, port)), None)
                    if s["type"] in ("PRI", "CAS") and vp:
                        known = vp in (node.live.get("isdn") or {}) or vp in node.types
                        state = ("down" if node.trunk_down(vp) else "up") if known else None
                    states.append(state)
                    ride = next((r for r in row["rides"] if r["type"] == s["type"]
                                 and r["slots"] == s["slots"]), None)
                    if not ride:
                        ride = {"type": s["type"], "slots": s["slots"], "state": state,
                                "id": circuit_id(c, codes, s["type"])}
                        row["rides"].append(ride)
                    elif state == "down":
                        ride["state"] = state
            elif c["type"] == "ETH" and port:
                if not _iface(node, port):
                    row["problems"].append(f"{places[c[e]['place']]} has no interface {port}")
                states.append(_int_state(node, port))
        known = [s for s in states if s]
        if known:
            row["up"] = "up" if set(known) == {"up"} else "part" if "up" in known else "down"
        out.append(row)
    return out
