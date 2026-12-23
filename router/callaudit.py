"""Can everything call everything?

Reads the running-config of every voice router and follows each call the way
IOS would: which dial peer the dialed digits match, what is stripped or
translated on the way out, which router the T1 or SIP leg lands on, what
that one does with the digits it receives, until a phone rings or the call
dies. No calls are placed and nothing is changed on a router.

What the configs can't say comes from the user: which T1 port is cabled to
which (`trunks`, from the circuit list in circuits.py), and which numbers live on gear this app doesn't manage
(`systems`, e.g. the show phone company).

IOS rules this follows (checked against a 2911 on 15.0(1)M4):
- a destination-pattern matches the START of the dialed string unless it
  ends in $; the peer with the most literal digits wins, then preference,
  then a random pick;
- a peer whose T1 is down isn't considered at all;
- analog and SCCP phones send one digit at a time, and the call leaves as
  soon as any fixed-length pattern is complete;
- POTS peers strip the literal digits they matched unless forward-digits or
  no digit-strip says otherwise; VoIP peers strip nothing.
"""
import re
from collections import deque

from .generate import ValidationError
from .parser import parse_running_config
from .phones import parse_sip_registrar

MAX_HOPS = 10
MAX_NUMBERS = 5000
FIX_TAGS = range(800, 899)          # 899-999 belong to the dial plan


# ---------------- patterns ----------------

_ANY = "0123456789ABCD*#"


class Pattern:
    """An IOS destination-pattern / incoming called-number."""

    def __init__(self, text):
        self.text = text
        body = text.strip()
        self.exact = body.endswith("$")
        body = body.rstrip("$")
        self.timed = body.endswith("T")
        body = body[:-1] if self.timed else body
        rx, self.literals, self.classes, lead = "", 0, 0, True
        self.lead = 0                # literal digits before the first wildcard
        self.positions = []          # what each position accepts
        i = 0
        while i < len(body):
            c = body[i]
            if c == ".":
                rx += f"[{re.escape(_ANY)}]"
                self.positions.append(set(_ANY))
                lead = False
            elif c == "[":
                j = body.find("]", i)
                j = len(body) if j < 0 else j
                cls = body[i + 1:j].replace(",", "")
                rx += f"[{cls}]"
                try:
                    self.positions.append({d for d in _ANY if re.match(f"[{cls}]", d)})
                except re.error:
                    raise ValidationError(f"can't read the pattern {text!r}")
                self.classes += 1
                lead = False
                i = j
            elif c in "()%?" or (c == "+" and i):
                rx += {"%": "*"}.get(c, c)
                lead = False
            elif c == ",":
                pass
            else:
                rx += re.escape(c)
                self.positions.append({c})
                self.literals += 1
                self.lead += lead
            i += 1
        self.plain = body if re.fullmatch(r"\+?[0-9A-D*#]+", body) and not self.timed else None
        try:
            self.rx = re.compile(rx)
        except re.error:
            raise ValidationError(f"can't read the pattern {text!r}")

    def full(self, digits):
        """The fixed-length pattern is complete with exactly these digits."""
        return not self.timed and bool(self.rx.fullmatch(digits))

    def match(self, digits):
        """Matches a number that arrived in one piece."""
        return bool(self.rx.fullmatch(digits) if self.exact and not self.timed
                    else self.rx.match(digits))

    def rank(self):
        return (-self.literals, -self.classes, self.timed)


def overlaps_longer(short, longer):
    """Would `short`, once complete, cut off someone dialing `longer`?"""
    if len(longer.positions) <= len(short.positions) and not longer.timed:
        return False
    return all(a & b for a, b in zip(short.positions, longer.positions))


def parse_numbers(text):
    """'1000-1023, 411' -> ['1000', ..., '411'] in order, no repeats."""
    out = {}
    for part in re.split(r"[,\s]+", (text or "").strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,15})(?:-(\d{1,15}))?", part)
        if not m:
            raise ValidationError(f"can't read {part!r} — use numbers and ranges "
                                  "like 2000-2199, 411")
        a, b = m.group(1), m.group(2) or m.group(1)
        if len(a) != len(b) or int(b) < int(a):
            raise ValidationError(f"bad range {part!r}")
        if int(b) - int(a) >= MAX_NUMBERS:
            raise ValidationError(f"{part} is more than {MAX_NUMBERS} numbers")
        for n in range(int(a), int(b) + 1):
            out[str(n).zfill(len(a))] = 1
        if len(out) > MAX_NUMBERS:
            raise ValidationError(f"more than {MAX_NUMBERS} numbers in one list")
    return list(out)


def ranges(nums):
    """['1000','1001','411'] -> '411, 1000-1001'."""
    out, run = [], []
    for n in sorted(set(nums), key=lambda x: (len(x), x)):
        if run and n.isdigit() and run[-1].isdigit() and len(n) == len(run[-1]) \
                and int(n) == int(run[-1]) + 1:
            run.append(n)
            continue
        if run:
            out.append(run)
        run = [n]
    if run:
        out.append(run)
    return ", ".join(r[0] if len(r) == 1 else f"{r[0]}-{r[-1]}" for r in out)


# ---------------- translation rules ----------------

_RULE = re.compile(r"rule (\d+) (reject )?/((?:\\.|[^/\\])*)/(?:\s+/((?:\\.|[^/\\])*)/)?")


def _ios_regex(s):
    """IOS writes groups as \\( \\); a bare parenthesis is literal."""
    out, i = "", 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            out += n if n in "()" else re.escape(n)
            i += 2
            continue
        out += "\\" + c if c in "(){}|" else c
        i += 1
    return out


def translate(rules, digits):
    """First matching rule applies. -> new digits, or None when rejected."""
    for _n, reject, match, repl in rules:
        m = re.search(match, digits)
        if not m:
            continue
        if reject:
            return None
        new = re.sub(r"\\(\d)|&", lambda g: (m.group(0) if g.group(0) == "&" else
                                              (m.group(int(g.group(1))) or "")
                                              if int(g.group(1)) <= m.re.groups else ""), repl)
        return digits[:m.start()] + new + digits[m.end():]
    return digits


# ---------------- live state ----------------

def parse_isdn_status(text):
    """`show isdn status` -> {'0/2/0:23': {'l1': 'ACTIVE', 'up': True}}"""
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"\s*ISDN Serial(\S+) interface", line)
        if m:
            cur = out.setdefault(m.group(1), {"l1": None, "l2": None, "up": False})
            want = None
            continue
        if cur is None:
            continue
        if "Layer 1 Status" in line:
            want = "l1"
        elif want == "l1" and line.strip():
            cur["l1"], want = line.strip(), None
        m = re.search(r"State = (\w+)", line)
        if m and cur["l2"] is None:
            cur["l2"] = m.group(1)
            cur["up"] = m.group(1) == "MULTIPLE_FRAME_ESTABLISHED"
    return out


def parse_port_types(text):
    """`show voice port summary` -> {port: {sig, admin, oper}}"""
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*(\d\S*)\s+(\S+)\s+(\S+)\s+(up|down)\s+(\S+)", line)
        if m:
            out[m.group(1)] = {"sig": m.group(3), "admin": m.group(4), "oper": m.group(5)}
    return out


# ---------------- one router ----------------

def _word(lines, start, idx=-1):
    for l in lines:
        if l.startswith(start):
            return l.split()[idx]
    return None


class Node:
    def __init__(self, dev_id, name, raw, live=None):
        self.id, self.name, self.raw = dev_id, name, raw
        self.live = live or {}
        p = self.parsed = parse_running_config(raw)
        lines = [l.rstrip() for l in raw.replace("\r", "").split("\n")]
        self.ports = {v["name"]: v for v in p["voice_ports"]}
        self.types = self.live.get("ports") or {}
        self.warnings = []

        # translation rules and profiles, COR lists, hunt groups
        self.rules, self.profiles, self.cor = {}, {}, {}
        pilots, cur = [], None
        for l in lines:
            if l and not l.startswith(" "):
                cur = l.split()
                if l.startswith("voice translation-rule "):
                    self.rules[cur[2]] = []
                elif l.startswith("voice translation-profile "):
                    self.profiles[cur[2]] = {}
                elif l.startswith("dial-peer cor list "):
                    self.cor[cur[3]] = set()
                continue
            c = l.strip()
            if not cur or not c:
                continue
            head = " ".join(cur[:2])
            if head == "voice translation-rule":
                m = _RULE.match(c)
                if m:
                    try:
                        self.rules[cur[2]].append((int(m.group(1)), bool(m.group(2)),
                                                   re.compile(_ios_regex(m.group(3))),
                                                   m.group(4) or ""))
                    except re.error:
                        self.warnings.append(f"translation rule {cur[2]}: can't read {c!r}")
            elif head == "voice translation-profile":
                m = re.match(r"translate (called|calling) (\d+)", c)
                if m:
                    self.profiles[cur[2]][m.group(1)] = m.group(2)
            elif " ".join(cur[:3]) == "dial-peer cor list" and c.startswith("member "):
                self.cor[cur[3]].add(c.split()[1])
            elif head in ("voice hunt-group", f"ephone-hunt {cur[1] if len(cur) > 1 else ''}"):
                m = re.match(r"pilot (?:number )?(\d+)", c)
                if m:
                    pilots.append((m.group(1), " ".join(cur[:2])))
        self.numexp = []
        for l in lines:
            m = re.match(r"num-exp (\S+) (\S+)", l)
            if m:
                self.numexp.append((Pattern(m.group(1)), m.group(2)))

        # addresses, SIP server, name lookups
        self.ips = {i["ip"]["address"] for i in p["interfaces"]
                    if i.get("ip") and i["ip"]["address"] != "dhcp"}
        g = p["voice_register_global"] or {}
        if g.get("source_address"):
            self.ips.add(g["source_address"])
        self.hosts = {h["name"].lower(): h["ips"][0] for h in p["dns"]["hosts"]}
        m = re.search(r"^ sip-server (\S+)", raw, re.M)
        self.sip_server = m.group(1) if m else None
        self.allow = set(re.findall(r"^ allow-connections (\S+ to \S+)", raw, re.M))
        m = re.search(r"^version (\d+)\.(\d+)", raw, re.M)
        self.version = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        # 15.1(2)T and later refuse SIP/H.323 calls from strangers
        self.guarded = self.version >= (15, 1) and "no ip address trusted authenticate" not in raw
        self.trusted = set(re.findall(r"^\s+ipv4 (\d+\.\d+\.\d+\.\d+)(?! \d)", raw, re.M))
        self.trust_all = bool(re.search(r"^\s+ipv4 0\.0\.0\.0 0\.0\.0\.0", raw, re.M))

        self.endpoints = {}       # number -> endpoint
        self.sources = []         # phones that can place calls
        self.peers = []
        for d in p["dial_peers"]:
            self._add_peer(d)
        self._add_cme(p, pilots)

    # ----- building -----
    def is_trunk(self, port):
        return ":" in (port or "")

    def _add_peer(self, d):
        rl = d["raw_lines"]
        tg = _word(rl, "trunkgroup ", 1)
        ports = [l.split(None, 1)[1] for l in rl if l.startswith("port ")]
        if tg and not ports:
            ports = [i["name"].replace("Serial", "") for i in self.parsed["interfaces"]
                     if i.get("trunk_group") == tg]
        q = {"tag": d["tag"], "kind": d["kind"], "desc": d["description"] or "",
             "ports": ports, "target": d["session_target"],
             "proto": "sip" if d["session_protocol"] == "sipv2" else "h323",
             "service": d["service"], "pref": d["preference"] or 0,
             "huntstop": d["huntstop"], "shut": d["shutdown"],
             "did": d["direct_inward_dial"], "forward": d["forward_digits"],
             "prefix": (d["prefix"] or "").replace(",", ""),
             "nostrip": "no digit-strip" in rl,
             "xin": d["translation_profile_in"], "xout": d["translation_profile_out"],
             "cor_in": _word(rl, "corlist incoming "), "cor_out": _word(rl, "corlist outgoing "),
             "pattern": None, "incoming": None, "answer": None, "ep": None}
        for key, val in (("pattern", d["destination_pattern"]),
                         ("incoming", d["incoming_called_number"]),
                         ("answer", _word(rl, "answer-address "))):
            if val:
                try:
                    q[key] = Pattern(val)
                except ValidationError as e:
                    self.warnings.append(f"dial peer {d['tag']}: {e}")
        for l in rl:
            if re.match(r"(destination (e164-pattern-map|uri|dpg)|session server-group|"
                        r"translate-outgoing|num-exp )", l):
                self.warnings.append(f"dial peer {d['tag']}: \"{l}\" isn't understood by "
                                     "the audit — check its calls by hand")
        self.peers.append(q)
        pat = q["pattern"]
        if q["shut"] or not pat:
            return
        if q["kind"] == "pots" and ports and not self.is_trunk(ports[0]):
            sig = self.types.get(ports[0], {}).get("sig", "")
            if pat.plain and not sig.startswith(("fxo", "e&m")):
                q["ep"] = self._endpoint(pat.plain, "phone", ports[0], q["desc"])
                if not any(s["where"] == ports[0] for s in self.sources):
                    vp = self.ports.get(ports[0]) or {"raw_lines": []}
                    self.sources.append({
                        "number": pat.plain, "kind": "analog", "where": ports[0],
                        "mode": "digits", "plar": vp.get("plar"),
                        "calling": vp.get("station_id_number") or pat.plain,
                        "xport": _word(vp["raw_lines"], "translation-profile incoming ")})
        elif q["service"] and pat.plain and "out-bound" in q["service"] or (
                q["service"] and pat.plain and q["kind"] == "voip"):
            q["ep"] = self._endpoint(pat.plain, "service", q["service"].split()[0], q["desc"])

    def _endpoint(self, number, kind, where, label=""):
        ep = self.endpoints.get(number)
        if not ep:
            ep = self.endpoints[number] = {"node": self.id, "number": number, "kind": kind,
                                           "where": where, "label": label, "all": []}
        ep["all"].append(where)
        return ep

    def _virtual(self, number, ep, pref=0, cor_out=None, desc=""):
        self.peers.append({
            "tag": desc, "kind": "voip", "desc": desc, "ports": [], "target": None,
            "proto": "sip", "service": None, "pref": pref, "huntstop": False, "shut": False,
            "did": True, "forward": None, "prefix": "", "nostrip": False, "xin": None,
            "xout": None, "cor_in": None, "cor_out": cor_out, "pattern": Pattern(number),
            "incoming": None, "answer": None, "ep": ep})

    def _phone(self, number, kind, where, label, lines, mode, desc):
        number = number.split()[0]
        if not number.isdigit():
            return
        ep = self._endpoint(number, "phone", where, label)
        self._virtual(number, ep, int(_word(lines, "preference ", 1) or 0),
                      _word(lines, "corlist outgoing "), desc)
        if not any(s["number"] == number for s in self.sources):
            self.sources.append({
                "number": number, "kind": kind, "where": where, "mode": mode, "plar": None,
                "calling": number, "xport": _word(lines, "translation-profile incoming "),
                "cor_in": _word(lines, "corlist incoming ")})

    def _add_cme(self, p, pilots):
        dns = {d["id"]: d for d in p["voice_register_dns"]}
        for pool in p["voice_register_pools"]:
            for dn in pool["dns"].values():
                d = dns.get(dn)
                if d and d["number"]:
                    self._phone(d["number"], "sip", pool["mac"] or f"pool {pool['id']}",
                                pool["description"] or d["name"] or "",
                                d["raw_lines"] + pool["raw_lines"], "block", f"SIP phone dn {dn}")
            for l in pool["raw_lines"]:
                m = re.match(r"number \d+ (\d+)$", l)
                if m:
                    self._phone(m.group(1), "sip", f"pool {pool['id']}",
                                pool["description"] or "", pool["raw_lines"], "block",
                                f"SIP pool {pool['id']}")
        used = {}
        for e in p["ephones"]:
            for dn in re.findall(r"\d+[:a-z](\d+(?:,\d+)*)", e["buttons"] or ""):
                for x in dn.split(","):
                    used.setdefault(int(x), e)
        for d in p["ephone_dns"]:
            if d["id"] in used and d["number"]:
                self._phone(d["number"], "sccp", used[d["id"]]["mac"] or f"ephone {used[d['id']]['id']}",
                            d["name"] or "", d["raw_lines"], "digits", f"SCCP phone dn {d['id']}")
        for number, what in pilots:
            self._virtual(number, self._endpoint(number, "hunt group", what), desc=what)
        # phones that signed in without a line of their own in the config
        for number, reg in (self.live.get("sip") or {}).items():
            if number not in self.endpoints:
                self._phone(number, "sip", reg.get("contact") or "registered", "signed-in SIP phone",
                            [], "block", f"registered SIP phone {number}")

    # ----- behaviour -----
    def trunk_down(self, port):
        i = (self.live.get("isdn") or {}).get(port)
        if i:
            return not i["up"]
        t = self.types.get(port)
        return bool(t and (t["admin"] == "down" or t["oper"] == "down"))

    def phone_down(self, ep):
        """Why this phone can't ring right now, or None."""
        if ep["kind"] != "phone":
            return None
        t = self.types.get(ep["where"])
        if t and t["admin"] == "down":
            return f"voice port {ep['where']} is shut down"
        src = next((s for s in self.sources if s["number"] == ep["number"]), None)
        sip = self.live.get("sip")
        if src and src["kind"] == "sip" and sip is not None and ep["number"] not in sip:
            return "the SIP phone isn't signed in"
        return None

    def rewrite(self, profile, which, digits):
        rule = self.profiles.get(profile or "", {}).get(which)
        if rule is None or digits is None:
            return digits
        return translate(self.rules.get(rule, []), digits)

    def cor_ok(self, cin, cout):
        if not cin or not cout:
            return True
        return self.cor.get(cin, set()) >= self.cor.get(cout, set())

    def inbound(self, kind, called, calling, port=None):
        """The dial peer IOS picks for the arriving side of a call."""
        cand = [q for q in self.peers if q["kind"] == kind and not q["shut"] and not
                (q["ep"] and q["target"] is None and kind == "voip" and not q["service"])]

        def best(key, digits):
            hits = [q for q in cand if q[key] and digits and q[key].match(digits)]
            return min(hits, key=lambda q: (q[key].rank(), port not in q["ports"]), default=None)
        hit = best("incoming", called) or best("answer", calling) or best("pattern", calling)
        if hit is None and port:
            hit = next((q for q in cand if port in q["ports"]), None)
        return hit


# ---------------- the whole network ----------------

class Network:
    """trunks: {"dev|port": "dev|port" or "sys:<id>"}; systems: [{id, name,
    host, numbers: [...]}] = phone systems this app doesn't manage."""

    def __init__(self, nodes, trunks=None, systems=None, names=None):
        self.names = names or ({}, {})       # circuit numbers, circuits.names()
        self.nodes = {n.id: n for n in nodes}
        self.systems = {s["id"]: dict(s, numbers=list(s.get("numbers") or []))
                        for s in systems or []}
        self.links = {}
        for a, b in (trunks or {}).items():
            a = tuple(a.split("|", 1))
            if a[0] not in self.nodes or not b:
                continue
            if b.startswith("sys:"):
                if b[4:] in self.systems:
                    self.links[a] = ("sys", b[4:])
            else:
                b = tuple(b.split("|", 1))
                self.links.setdefault(a, ("port",) + b)
                if b[0] in self.nodes:
                    self.links.setdefault(b, ("port",) + a)
        self.by_ip = {ip: n.id for n in nodes for ip in n.ips}
        self.hosts = {s["host"].lower(): s["id"] for s in self.systems.values() if s.get("host")}
        # the owner of every number; a number we manage beats the same one in
        # an outside list
        self.owners = {}
        for n in nodes:
            for num in n.endpoints:
                self.owners.setdefault(num, []).append(("node", n.id))
        for s in self.systems.values():
            s["numbers"] = [x for x in s["numbers"]
                            if not any(k == "node" for k, _ in self.owners.get(x, []))]
            for num in s["numbers"]:
                self.owners.setdefault(num, []).append(("sys", s["id"]))

    def place_name(self, place):
        kind, pid = place
        return (self.nodes[pid].name if kind == "node" else self.systems[pid]["name"])

    def t1(self, node, port):
        """'T1 0/3/0:23 (circuit 101)'"""
        num = self.names[0].get((node.id, port.split(":")[0]))
        return f"T1 {port}" + (f" (circuit {num})" if num else "")

    def sip(self, node, where):
        num = self.names[1].get(frozenset((f"dev:{node.id}", {"node": "dev:"}.get(
            where[0], "sys:") + where[1])))
        return f" (circuit {num})" if num else ""

    def resolve(self, node, target):
        """session target -> ('node', id) | ('sys', id) | ('self',) | None"""
        t = target or ""
        if t == "sip-server":
            t = node.sip_server or ""
        if t.startswith("loopback"):
            return ("self",)
        m = re.match(r"(ipv4|dns):([^\s:]+)", t)
        if not m:
            return None
        host = m.group(2).lower()
        for h in (host, node.hosts.get(host, host)):
            if h in node.ips:
                return ("self",)
            if h in self.hosts:
                return ("sys", self.hosts[h])
            if h in self.by_ip:
                return ("node", self.by_ip[h])
        sid = "auto:" + host             # somewhere we know nothing about
        self.systems.setdefault(sid, {"id": sid, "name": host, "host": host,
                                      "numbers": [], "auto": True})
        self.hosts[host] = sid
        return ("sys", sid)

    # ----- following a call -----
    def call(self, node_id, source, digits, live=False):
        """A phone on a managed router dials."""
        node = self.nodes[node_id]
        st = _Call(self, live, None)
        if source["kind"] == "analog":
            q = node.inbound("pots", None, source["calling"], source["where"])
            cor, xin = (q["cor_in"], q["xin"]) if q else (None, None)
        else:
            cor, xin = source.get("cor_in"), None
        leg = {"voip": source["kind"] == "sip", "proto": "sip", "cor": cor,
               "x": [source.get("xport"), xin], "mode": source["mode"]}
        return st.route(node, digits, source["calling"], leg)

    def call_from_system(self, sid, entry, digits, live=False):
        """A call arriving from outside, at `entry` = (node, port or None)."""
        st = _Call(self, live, sid)
        node = self.nodes[entry[0]]
        if entry[1]:
            if live and node.trunk_down(entry[1]):
                return st.done("down", f"{self.t1(node, entry[1])} on {node.name} is down", node)
            return st.arrive_pots(node, entry[1], digits, None)
        return st.arrive_voip(node, digits, None, "sip", {self.systems[sid].get("host")})

    def entries(self, sid):
        """Where calls from an outside system come in."""
        out = [a for a, b in sorted(self.links.items()) if b == ("sys", sid)]
        for n in self.nodes.values():
            if any(q["kind"] == "voip" and q["target"] and not q["shut"] and not q["ep"]
                   and self.resolve(n, q["target"]) == ("sys", sid) for q in n.peers):
                out.append((n.id, None))
        return out

    def judge(self, digits, r):
        """Did the call that rang somewhere ring the right phone?"""
        if r["code"] != "ok":
            return r
        end, owners = r["end"], self.owners.get(digits, [])
        if end[0] == "node":
            if ("node", end[1]) in owners and end[2] == digits:
                return r
            return dict(r, code="wrong",
                        reason=f"rings {end[2]} on {self.place_name(end[:2])} instead")
        if ("sys", end[1]) in owners:
            if end[2] == digits:
                return r
            return dict(r, code="mangled",
                        reason=f"{self.place_name(end[:2])} gets the wrong digits "
                               f"({_shape(digits, end[2])})")
        if owners:
            return dict(r, code="wrong",
                        reason=f"goes out to {self.place_name(end[:2])} instead of "
                               f"{self.place_name(owners[0])}")
        return r


def _shape(want, got):
    if want.endswith(got) and got:
        return f"only the last {len(got)} of {len(want)}"
    return "not the ones dialed"


class _Call:
    """One call on its way through the network."""

    def __init__(self, net, live, origin):
        self.net, self.live, self.origin = net, live, origin
        self.hops, self.seen, self.strip = [], [], None

    def hop(self, node, text, peer=None):
        self.hops.append({"router": node.name, "node": node.id,
                          "peer": peer["tag"] if peer else None, "text": text})

    def done(self, code, reason, node=None, end=None, **more):
        return {"code": code, "reason": reason, "at": node.id if node else None,
                "end": end, "hops": list(self.hops), "strip": self.strip, **more}

    # ----- arriving -----
    def arrive_pots(self, node, port, called, calling):
        q = node.inbound("pots", called, calling, port)
        self.hop(node, f"arrives on {self.net.t1(node, port)} as {called or 'no digits'}", q)
        if q and q["service"] and "out-bound" not in q["service"]:
            ep = {"node": node.id, "number": called, "kind": "service",
                  "where": q["service"].split()[0]}
            return self.finish(node, ep, called)
        if not q or not q["did"]:
            return self.done("nodid", f"{node.name} gives calls from {self.net.t1(node, port)} a second dial tone "
                             "instead of connecting them (no direct-inward-dial"
                             + (f" on dial peer {q['tag']})" if q else " peer for that port)"),
                             node, port=port, peer=q["tag"] if q else None)
        vp = node.ports.get(port) or {"raw_lines": []}
        return self.route(node, called, calling, {
            "voip": False, "proto": None, "cor": q["cor_in"], "mode": "block",
            "x": [_word(vp["raw_lines"], "translation-profile incoming "), q["xin"]]})

    def arrive_voip(self, node, called, calling, proto, src):
        q = node.inbound("voip", called, calling)
        self.hop(node, f"arrives over the network as {called}", q)
        if node.guarded and not node.trust_all:
            known = node.trusted | {m.group(1) for p in node.peers for m in
                                    [re.match(r"ipv4:([\d.]+)", p["target"] or "")] if m}
            if node.sip_server and "sip-server" in {p["target"] for p in node.peers}:
                known.add(re.sub(r"^\w+:|:\d+$", "", node.sip_server))
            if not known & src:
                return self.done("trust", f"{node.name} refuses network calls from addresses it "
                                 "doesn't know (ip address trusted list)", node)
        return self.route(node, called, calling, {
            "voip": True, "proto": proto, "cor": q["cor_in"] if q else None,
            "mode": "block", "x": [q["xin"]] if q else []})

    # ----- choosing a dial peer -----
    def route(self, node, called, calling, leg):
        for prof in leg["x"]:
            new = node.rewrite(prof, "called", called)
            if new is None:
                return self.done("rejected", f"{node.name} rejects the call (translation "
                                 f"profile {prof})", node)
            if new != called:
                self.hop(node, f"translated {called} → {new} (profile {prof})")
            called, calling = new, node.rewrite(prof, "calling", calling)
        for pat, new in node.numexp:
            if pat.match(called):
                keep = len(new) - len(new.rstrip("."))
                new = new.rstrip(".") + (called[-keep:] if keep else "")
                self.hop(node, f"num-exp {called} → {new}")
                called = new
                break
        here = (node.id, called)
        if here in self.seen or len(self.seen) >= MAX_HOPS:
            ring = self.seen[self.seen.index(here):] if here in self.seen else self.seen
            names = sorted({self.net.nodes[n].name for n, _ in ring})
            return self.done("loop", (f"loops between {' and '.join(names)}" if len(names) > 1
                                      else f"loops on {names[0]}")
                             + " until every channel is busy", node)
        self.seen.append(here)

        peers = [q for q in node.peers if q["pattern"] and not q["shut"]]
        down = []
        if self.live:
            for q in list(peers):
                if q["ports"] and all(node.is_trunk(p) and node.trunk_down(p) for p in q["ports"]):
                    peers.remove(q)
                    down.append(q)
        dialed = called
        if leg["mode"] == "digits":
            hits = []
            for i in range(1, len(called) + 1):
                hits = [q for q in peers if q["pattern"].full(called[:i])]
                if hits:
                    dialed = called[:i]
                    break
            if not hits:
                hits = [q for q in peers if q["pattern"].timed and q["pattern"].match(called)]
        else:
            hits = [q for q in peers if q["pattern"].match(called)]
        if dialed != called:
            q = min(hits, key=lambda q: q["pattern"].rank())
            self.hop(node, f"stops listening after {dialed}: dial peer {q['tag']} "
                     f"({q['pattern'].text}) is already complete", q)
        if not hits:
            lost = [q for q in down if q["pattern"].match(called)]
            if lost:
                return self.done("down", f"{self.net.t1(node, lost[0]['ports'][0])} on "
                                 f"{node.name} is down", node)
            self.hop(node, f"no dial peer matches {called}")
            return self.done("nomatch", f"{node.name} has no dial peer for it", node, called=called)

        tiers = {}
        for q in hits:
            tiers.setdefault((q["pattern"].rank(), q["pref"]), []).append(q)
        last = None
        for key in sorted(tiers):
            tries = []
            for q in tiers[key]:
                keep, seen = len(self.hops), list(self.seen)
                r = self.leave(node, q, dialed, calling, leg)
                if r["code"] == "ok" and dialed != called:
                    r = dict(r, code="cutoff", reason=f"{node.name} stops listening after "
                             f"{len(dialed)} digits (dial peer {q['tag']}, {q['pattern'].text})")
                tries.append((q, r))
                del self.hops[keep:]
                self.seen = seen
            ends = {(r["code"], str(r["end"])) for _, r in tries}
            bad = [r for _, r in tries if r["code"] != "ok"]
            if len(ends) > 1 and bad and len(bad) < len(tries):
                tags = ", ".join(str(q["tag"]) for q, _ in tries)
                return dict(bad[0], code="random",
                            reason=f"{node.name} picks at random between dial peers {tags}, "
                                   f"and one of them fails: {bad[0]['reason']}")
            r = bad[0] if bad else tries[0][1]
            if r["code"] == "ok" or not r.get("hunt") or any(q["huntstop"] for q, _ in tries):
                return r if last is None or r["code"] == "ok" else last
            last = last or r
        return last

    # ----- leaving -----
    def leave(self, node, q, called, calling, leg):
        why = f"dial peer {q['tag']} ({q['pattern'].text})"
        if not node.cor_ok(leg["cor"], q["cor_out"]):
            self.hop(node, f"{why} isn't allowed for this caller (COR)", q)
            return self.done("cor", f"{node.name}: this phone isn't allowed to use dial peer "
                             f"{q['tag']} (COR list)", node, hunt=True)
        if q["ep"]:
            return self.finish(node, q["ep"], called, q)
        out = node.rewrite(q["xout"], "called", called)
        if out is None:
            return self.done("rejected", f"{node.name} rejects the call (translation profile "
                             f"{q['xout']})", node)
        if q["kind"] == "pots":
            return self.leave_pots(node, q, called, out, calling, why)
        where = self.net.resolve(node, q["target"])
        if where is None:
            self.hop(node, f"{why} has no usable session target", q)
            return self.done("notarget", f"{node.name}: dial peer {q['tag']} has no usable "
                             "session target", node, hunt=True)
        if where == ("self",):
            return self.finish(node, {"node": node.id, "number": called, "kind": "service",
                                      "where": q["service"] or "loopback"}, called, q)
        name = self.net.place_name(where)
        self.hop(node, f"{why} → {name} over the network{self.net.sip(node, where)} as {out}", q)
        if leg["voip"] and f"{leg['proto']} to {q['proto']}" not in node.allow:
            return self.done("allow", f"{node.name} won't connect one network call to another "
                             f"(allow-connections {leg['proto']} to {q['proto']} is missing)", node)
        if where[0] == "sys":
            return self.hand_over(node, where[1], out)
        return self.arrive_voip(self.net.nodes[where[1]], out,
                                node.rewrite(q["xout"], "calling", calling), q["proto"], node.ips)

    def leave_pots(self, node, q, called, out, calling, why):
        if not q["ports"]:
            self.hop(node, f"{why} has no port", q)
            if q["huntstop"]:
                return self.done("blocked", f"{node.name}: dial peer {q['tag']} "
                                 f"({q['pattern'].text}) blocks it", node)
            return self.done("notarget", f"{node.name}: dial peer {q['tag']} has no port",
                             node, hunt=True)
        port = q["ports"][0]
        if self.live:
            port = next((p for p in q["ports"] if not node.trunk_down(p)), port)
        fwd = (q["forward"] or "").lower()
        if fwd == "all" or q["nostrip"]:
            sent = out
        elif fwd.isdigit():
            sent = out[-int(fwd):] if int(fwd) else ""
        elif fwd == "extra":
            sent = out[len(q["pattern"].positions):]
        else:
            # translated digits no longer line up with the pattern
            sent = out if q["xout"] and out != called else out[q["pattern"].lead:]
        sent = q["prefix"] + sent
        if sent != called and not (q["xout"] or q["prefix"]) and self.strip is None:
            self.strip = (node.id, q["tag"])
        self.hop(node, f"{why} → {self.net.t1(node, port) if node.is_trunk(port) else 'port ' + port}, sends "
                 f"{sent or 'no digits'}", q)
        link = self.net.links.get((node.id, port))
        if not link:
            return self.done("unlinked", f"goes out {self.net.t1(node, port)} on {node.name}, and the audit "
                             "hasn't been told where that goes", node, port=port)
        if link[0] == "sys":
            return self.hand_over(node, link[1], sent)
        far = self.net.nodes.get(link[1])
        if not far:
            return self.done("unread", f"goes out {self.net.t1(node, port)} on {node.name} to a router that "
                             "couldn't be read", node)
        if self.live and far.trunk_down(link[2]):
            return self.done("down", f"{self.net.t1(far, link[2])} on {far.name} is down", far)
        return self.arrive_pots(far, link[2], sent, node.rewrite(q["xout"], "calling", calling))

    def hand_over(self, node, sid, digits):
        name = self.net.systems[sid]["name"]
        if sid == self.origin:
            return self.done("loop", f"{node.name} sends it straight back to {name}", node)
        return self.done("ok", f"handed to {name}", node, ("sys", sid, digits))

    def finish(self, node, ep, called, q=None):
        what = {"phone": f"rings {ep['number']} (port {ep['where']})",
                "service": f"answered by the {ep['where']} program",
                "hunt group": f"rings the group {ep['where']}"}[ep["kind"]]
        self.hop(node, what, q)
        gone = node.phone_down(ep) if self.live else None
        if gone:
            return self.done("down", f"{node.name}: {gone}", node)
        return self.done("ok", what, node, ("node", node.id, ep["number"]))


# ---------------- the audit ----------------

TITLES = {
    "nomatch": "No route", "loop": "Loop", "nodid": "Second dial tone",
    "blocked": "Blocked", "unlinked": "T1 not linked yet", "unread": "Far router not read",
    "wrong": "Wrong phone", "mangled": "Wrong digits sent", "cutoff": "Dialing cut short",
    "cor": "Not allowed", "trust": "Refused by the far router", "rejected": "Rejected",
    "allow": "Can't connect network calls", "notarget": "Dial peer leads nowhere",
    "random": "Fails some of the time", "down": "Link or phone is down",
    "looprisk": "Unused numbers loop", "duplicate": "Same number twice",
    "hotline": "Hotline doesn't get through", "link": "T1 ends don't agree",
}


def _groups(net, focus=None):
    """Phones that are treated alike are followed once:
    [{place, numbers, run(digits, live)}]"""
    out = []
    for n in net.nodes.values():
        by = {}
        for s in n.sources:
            if s["plar"]:
                continue
            q = (n.inbound("pots", None, s["calling"], s["where"])
                 if s["kind"] == "analog" else None)
            key = (s["mode"], s["kind"] == "sip", s.get("xport"), s.get("cor_in"),
                   q["xin"] if q else None, q["cor_in"] if q else None)
            by.setdefault(key, []).append(s)
        for src in by.values():
            out.append({"place": ("node", n.id), "numbers": [s["number"] for s in src],
                        "run": lambda d, live, n=n, s=src[0]: net.call(n.id, s, d, live)})
    for sid, s in list(net.systems.items()):
        for e in net.entries(sid):
            out.append({"place": ("sys", sid), "numbers": None, "entry": e,
                        "run": lambda d, live, sid=sid, e=e: net.call_from_system(sid, e, d, live)})
    return out


def _link_checks(net):
    issues = []
    for (dev, port), b in sorted(net.links.items()):
        a = net.nodes[dev]
        if port not in a.ports:
            issues.append((dev, f"{a.name} has no voice port {port} — pick the port again"))
            continue
        if b[0] != "port" or b[1] not in net.nodes or (b[1], b[2]) < (dev, port):
            continue
        z = net.nodes[b[1]]

        def side(n, p):
            c = next((c for c in n.parsed["controllers"] if c["id"] == p.split(":")[0]), None)
            i = next((i for i in n.parsed["interfaces"] if i["name"] == "Serial" + p), None)
            return (c and c["pri_group"] and c["pri_group"]["slots"],
                    "network" if i and i["isdn_protocol_emulate"] == "network" else "user",
                    i and (i["isdn_switch_type"] or n.parsed["isdn_switch_type"]))
        if port.endswith(":23") and b[2].endswith(":23") and b[2] in z.ports:
            sa, sz = side(a, port), side(z, b[2])
            ends = f"{a.name} {port} and {z.name} {b[2]}"
            if sa[1] == sz[1]:
                issues.append((dev, f"{ends} are both the {sa[1]} side — one end needs "
                               "\"isdn protocol-emulate network\""))
            if sa[2] != sz[2]:
                issues.append((dev, f"{ends} use different switch types ({sa[2]}, {sz[2]})"))
            if sa[0] and sz[0] and sa[0] != sz[0]:
                issues.append((dev, f"{ends} don't use the same timeslots"))
    return issues


def check(net, focus=None):
    """Follow every call. -> {cells, issues, summary, fails}"""
    groups = _groups(net)
    cells, issues, fails = {}, {}, []
    total = {"ok": 0, "down": 0, "warn": 0, "fail": 0}

    def note(code, status, at, frm, to, reason, src, dst, hops):
        key = (code, status, at, frm, to, reason)
        i = issues.setdefault(key, {
            "code": code, "title": TITLES[code], "status": status, "at": at, "reason": reason,
            "from": net.place_name(frm) if frm else None, "to": net.place_name(to) if to else None,
            "src": set(), "dst": set(), "hops": hops, "count": 0})
        i["src"].update(src)
        i["dst"].update(dst)
        return i

    for g in groups:
        for num, owners in net.owners.items():
            place = owners[0]
            srcs = g["numbers"]
            if srcs is not None:
                srcs = [s for s in srcs if s != num or g["place"] not in owners]
                if focus and num != focus:
                    srcs = [s for s in srcs if s == focus]
                if not srcs:
                    continue
            elif place[0] == "sys" or (focus and num != focus):
                continue                 # outside to outside isn't ours to check
            r = net.judge(num, g["run"](num, False))
            status = "ok" if r["code"] == "ok" else "warn" if r["code"] == "random" else "fail"
            if status == "ok":
                now = net.judge(num, g["run"](num, True))
                if now["code"] != "ok":
                    r, status = now, "down"
            n = len(srcs) if srcs is not None else 1
            total[status] += n
            c = cells.setdefault((g["place"], place), {"ok": 0, "down": 0, "warn": 0, "fail": 0})
            c[status] += n
            if status != "ok":
                i = note("down" if status == "down" else r["code"], status, r["at"], g["place"],
                         place, r["reason"], srcs or [], [num], r["hops"])
                i["count"] += n
                if status != "down":
                    fails.append((num, place, r))

    if not focus:
        for n in net.nodes.values():
            for s in n.sources:
                if s["plar"]:
                    r = net.call(n.id, dict(s, mode="block"), s["plar"])
                    if r["code"] != "ok":
                        note("hotline", "fail", r["at"], ("node", n.id), None, r["reason"],
                             [s["number"]], [s["plar"]], r["hops"])["count"] += 1
        for num, owners in net.owners.items():
            if len(owners) > 1:
                note("duplicate", "warn", None, None, None, "is on "
                     + " and ".join(net.place_name(o) for o in owners)
                     + "; each router rings its own", [], [num], [])["count"] += 1
        for dev, text in _link_checks(net):
            note("link", "warn", dev, None, None, text, [], [], [])["count"] += 1
        # numbers nobody has, next to ones somebody does: they should just
        # fail, not bounce between two routers and use up the T1
        blocks = {num[:-2]: o[0] for num, o in net.owners.items()
                  if o[0][0] == "node" and len(num) == 4}
        for b in blocks:
            for k in range(100):
                num = f"{b}{k:02d}"
                if num in net.owners:
                    continue
                for g in groups:
                    r = g["run"](num, False)
                    if r["code"] == "loop":
                        i = note("looprisk", "warn", blocks[b][1], None, None,
                                 r["reason"], [], [num], r["hops"])
                        i["count"] += 1
    order = {"fail": 0, "warn": 1, "down": 2}
    out = sorted(issues.values(), key=lambda i: (order[i["status"]], -i["count"]))
    for i in out:
        i["src_text"], i["dst_text"] = ranges(i.pop("src")), ranges(i.pop("dst"))
    return {"cells": cells, "issues": out, "summary": total, "fails": fails}


# ---------------- suggested dial peers ----------------

def _cover(nums, others, least):
    """The fewest patterns that catch every number in `nums` and none in
    `others`, each keeping at least `least` literal digits."""
    out = []

    def walk(prefix, size, mine):
        rest = size - len(prefix)
        clash = any(len(o) == size and o.startswith(prefix) for o in others)
        if rest == 0 or (not clash and len(prefix) >= min(least, size)):
            out.append(prefix + "." * rest)
            return
        for d in sorted({m[len(prefix)] for m in mine}):
            walk(prefix + d, size, [m for m in mine if m[len(prefix)] == d])
    for size in sorted({len(n) for n in nums}):
        mine = [n for n in nums if len(n) == size]
        if size < 4:
            # 0, 411: exactly those. Without the $ a 411 peer would also take
            # 4110-4119 when the number arrives in one piece (T1, SIP)
            out.extend(n + "$" for n in sorted(mine))
        else:
            walk("", size, mine)
    return out


def _next_hop(net, start, goal):
    """First step from router `start` towards `goal`, over the T1s and
    network peers that already exist."""
    def steps(nid):
        for (dev, port), b in sorted(net.links.items()):
            if dev == nid:
                yield (("sys", b[1]) if b[0] == "sys" else ("node", b[1])), {"port": port}
        for q in net.nodes[nid].peers:
            if q["kind"] == "voip" and q["target"] and not q["shut"] and not q["ep"]:
                w = net.resolve(net.nodes[nid], q["target"])
                if w and w != ("self",):
                    yield w, {"target": q["target"], "proto": q["proto"]}
    todo, seen = deque([(("node", start), None)]), {("node", start)}
    while todo:
        here, first = todo.popleft()
        if here == goal:
            return first
        if here[0] == "sys" or here[1] not in net.nodes:
            continue
        for there, how in steps(here[1]):
            if there not in seen:
                seen.add(there)
                todo.append((there, first or how))
    return None


def _free_tag(node):
    used = {q["tag"] for q in node.peers}
    return next((t for t in FIX_TAGS if t not in used), None)


def _fixes_once(net, result):
    """One round of commands: {device: [commands]}, plus cautions."""
    fixes, cautions, routes, short = {}, [], {}, {}
    done = set()
    for num, place, r in result["fails"]:
        if r["strip"] and r["code"] in ("nomatch", "mangled", "wrong"):
            dev, tag = r["strip"]
            if (dev, tag) not in done:
                done.add((dev, tag))
                fixes.setdefault(dev, []).append([f"dial-peer voice {tag} pots",
                                                  " forward-digits all", "exit"])
        elif r["code"] == "nomatch" and r.get("called") == num:
            routes.setdefault((r["at"], place), set()).add(num)
        elif r["code"] == "nodid" and (r["at"], r["port"]) not in done:
            done.add((r["at"], r["port"]))
            fixes.setdefault(r["at"], []).append(
                [f"dial-peer voice {r['peer']} pots", " direct-inward-dial", "exit"]
                if r["peer"] else
                ["dial-peer voice {tag} pots", " description calls in from T1 " + r["port"],
                 " incoming called-number .", " direct-inward-dial", f" port {r['port']}", "exit"])
    for (dev, place), nums in sorted(routes.items()):
        node, how = net.nodes[dev], _next_hop(net, dev, place)
        if place == ("node", dev) or not how:
            continue
        nosip = next((f" {w}" for w in ("no sip-register", "no register e164")
                      if re.search(rf"^ {w}", node.raw, re.M)), None)
        others = [n for n, o in net.owners.items() if place not in o and ("node", dev) not in o]
        for pat in _cover(nums, others, 2 if place[0] == "node" else 1):
            cmd = [f"dial-peer voice {{tag}} {'pots' if 'port' in how else 'voip'}",
                   f" description to {net.place_name(place)} (call audit)",
                   f" destination-pattern {pat}"]
            if "port" in how:
                cmd += [f" port {how['port']}", " forward-digits all"] + ([nosip] if nosip else [])
            else:
                cmd += ([" session protocol sipv2"] if how["proto"] == "sip" else []) + [
                    f" session target {how['target']}", " dtmf-relay rtp-nte", " codec g711ulaw",
                    " no vad"]
            fixes.setdefault(dev, []).append(cmd + ["exit"])
            hurt = [q for q in node.peers if q["pattern"] and not q["shut"] and not q["ep"]
                    and overlaps_longer(Pattern(pat), q["pattern"])]
            if hurt and any(x["mode"] == "digits" for x in node.sources):
                short.setdefault(dev, []).append((pat, [q["tag"] for q in hurt]))
    for dev, hits in short.items():
        starts = ", ".join(p.rstrip(".$") for p, _ in hits)
        tags = ", ".join(str(t) for t in sorted({t for _, h in hits for t in h}))
        cautions.append(f"{net.nodes[dev].name}: analog phones there would no longer be able to dial "
                        f"longer numbers starting with {starts} (dial peers {tags} take those now)")
    if not fixes:                       # the routes are right: now stop the loops
        for i in result["issues"]:
            if i["code"] != "looprisk" or not i["at"]:
                continue
            node = net.nodes[i["at"]]
            for pre in sorted({n[:-2] for n in parse_numbers(i["dst_text"])}):
                pat = pre + ".."
                if (node.id, pat) in done or any(q["pattern"] and q["pattern"].text == pat
                                                 for q in node.peers):
                    continue
                done.add((node.id, pat))
                fixes.setdefault(node.id, []).append(
                    ["dial-peer voice {tag} pots", f" description unused {pre}xx stop here (call audit)",
                     f" destination-pattern {pat}", " huntstop", "exit"])
    return fixes, cautions


def apply_text(raw, commands):
    """The running-config as it would read after these dial-peer commands."""
    lines = raw.replace("\r", "").split("\n")
    for c in commands:
        if c.strip() == "exit" or c.startswith("no "):
            continue
        if not c.startswith(" "):
            head = c
            if head not in lines:
                lines += [head]
            at = lines.index(head) + 1
            while at < len(lines) and lines[at].startswith(" "):
                at += 1
        else:
            lines.insert(at, c)
            at += 1
    return "\n".join(lines).rstrip("\n") + "\n"


def _rebuild(net, changed):
    """The same network with new config text for some routers."""
    nodes = [Node(n.id, n.name, changed[n.id], n.live) if n.id in changed else n
             for n in net.nodes.values()]
    trunks = {"|".join(a): f"sys:{b[1]}" if b[0] == "sys" else f"{b[1]}|{b[2]}"
              for a, b in net.links.items()}
    return Network(nodes, trunks, [s for s in net.systems.values() if not s.get("auto")],
                   net.names)


def suggest(net, result, focus=None, rounds=6):
    """Dial peers that would fix what failed, proven by running the audit
    again with them in place. -> {commands, cautions, after}"""
    all_cmds, cautions, after = {}, [], result
    for _ in range(rounds):
        fixes, warn = _fixes_once(net, after)
        if not fixes:
            break
        changed = {}
        for dev, blocks in fixes.items():
            node = net.nodes[dev]
            raw = node.raw
            for b in blocks:
                if "{tag}" in b[0]:
                    tag = _free_tag(Node(dev, node.name, raw, node.live))
                    if tag is None:
                        continue
                    b = [b[0].format(tag=tag)] + b[1:]
                raw = apply_text(raw, b)
                all_cmds.setdefault(dev, []).extend(b)
            changed[dev] = raw
        cautions += [w for w in warn if w not in cautions]
        net = _rebuild(net, changed)
        after = check(net, focus)
    return {"commands": all_cmds, "cautions": cautions, "after": after if all_cmds else None}


# ---------------- the report ----------------

def report(net, focus=None):
    res = check(net, focus)
    fix = suggest(net, res, focus)
    places = [("node", n) for n in net.nodes] + [("sys", s) for s in net.systems]
    count = {p: 0 for p in places}
    for o in net.owners.values():
        count[o[0]] += 1

    def cells(r):
        return [{"from": places.index(a), "to": places.index(b), **c}
                for (a, b), c in r["cells"].items()]
    return {
        "summary": res["summary"], "cells": cells(res), "issues": res["issues"],
        "places": [{"kind": k, "id": i, "name": net.place_name((k, i)), "numbers": count[(k, i)],
                    "list": ranges([n for n, o in net.owners.items() if (k, i) in o]),
                    "auto": k == "sys" and bool(net.systems[i].get("auto"))} for k, i in places],
        "warnings": [f"{n.name}: {w}" for n in net.nodes.values() for w in n.warnings],
        "fix": {"commands": [{"device": d, "name": net.nodes[d].name, "commands": c}
                             for d, c in fix["commands"].items()],
                "cautions": fix["cautions"],
                "after": fix["after"] and fix["after"]["summary"],
                "left": fix["after"]["issues"] if fix["after"] else []},
    }


def add_number(node, number):
    """What the config would look like with a new analog line `number`:
    -> (node, commands). Uses the first jack without a dial peer."""
    used = {p for q in node.peers for p in q["ports"]}
    jack = next((p for p in node.ports if not node.is_trunk(p) and p not in used
                 and not node.types.get(p, {}).get("sig", "").startswith(("fxo", "e&m"))), None)
    tags = {q["tag"] for q in node.peers}
    tag = int(number) if number.isdigit() and 0 < int(number) < 2 ** 31 - 1 else 0
    if not tag or tag in tags or 800 <= tag <= 999 or 1500 <= tag <= 1549:
        tag = next(t for t in range(2000, 100000) if t not in tags)
    cmds = [f"dial-peer voice {tag} pots", f" destination-pattern {number}",
            f" port {jack or '9/9/9'}", "exit"]
    return Node(node.id, node.name, apply_text(node.raw, cmds), node.live), cmds, jack
