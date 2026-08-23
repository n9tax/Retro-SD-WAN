"""Dial-plan builder: trunk in/out rules, outside-line access digit,
unknown-extension forwarding, and excluded number ranges.

The app owns dial peers tagged 900-999:
  900        access-digit outside line (e.g. "9T" -> trunk)
  901        unknown 4-digit extensions -> trunk (preference 5, so real
             local extensions always win)
  950-999    blocked ranges (huntstop, no port -> call fails)
Everything else (per-port extension peers, the inbound trunk peer) is
left alone, except that the inbound trunk peer loses any wildcard
destination-pattern it had (tag OUT_UNKNOWN takes that job over).
"""
import re

from .generate import ValidationError

TAG_OUTSIDE = 900
TAG_UNKNOWN = 901
TAG_BLOCK_BASE = 950
TAG_BLOCK_MAX = 999


def _merge_full_blocks(patterns):
    """Collapse pre0..., pre1..., pre2... runs into pre[0-2]..."""
    out = []
    i = 0
    while i < len(patterns):
        m = re.match(r"^(.*?)(\d)(\.*)$", patterns[i])
        if not m:
            out.append(patterns[i])
            i += 1
            continue
        pre, d, dots = m.group(1), int(m.group(2)), m.group(3)
        j = i
        while j + 1 < len(patterns):
            m2 = re.match(r"^(.*?)(\d)(\.*)$", patterns[j + 1])
            if m2 and m2.group(1) == pre and m2.group(3) == dots \
                    and int(m2.group(2)) == int(re.match(
                        r"^(.*?)(\d)(\.*)$", patterns[j]).group(2)) + 1:
                j += 1
            else:
                break
        if j > i:
            lastd = int(re.match(r"^(.*?)(\d)(\.*)$", patterns[j]).group(2))
            out.append(f"{pre}[{d}-{lastd}]{dots}")
            i = j + 1
        else:
            out.append(patterns[i])
            i += 1
    return out


def range_to_patterns(a, b):
    """Numeric range (same digit count) -> minimal IOS wildcard patterns."""
    a, b = str(a), str(b)
    if not (a.isdigit() and b.isdigit()):
        raise ValidationError(f"range {a}-{b} must be numeric")
    if len(a) != len(b):
        raise ValidationError(
            f"range ends must have the same number of digits ({a}-{b})")
    if int(a) > int(b):
        a, b = b, a

    def helper(lo, hi):
        if lo == hi:
            return [lo]
        i = 0
        while lo[i] == hi[i]:
            i += 1
        pre, l, h = lo[:i], lo[i:], hi[i:]
        rest = len(l) - 1
        if all(c == "0" for c in l[1:]) and all(c == "9" for c in h[1:]):
            if l[0] == "0" and h[0] == "9":
                return [pre + "." * (rest + 1)]
            if l[0] == h[0]:
                return [pre + l[0] + "." * rest]
            return [pre + f"[{l[0]}-{h[0]}]" + "." * rest]
        pats = []
        top_of_lo = pre + l[0] + "9" * rest
        if lo == pre + l[0] + "0" * rest:
            pats.append(pre + l[0] + "." * rest)
        else:
            pats += helper(lo, top_of_lo)
        mid = [pre + str(d) + "." * rest
               for d in range(int(l[0]) + 1, int(h[0]))]
        pats += mid
        bottom_of_hi = pre + h[0] + "0" * rest
        if hi == pre + h[0] + "9" * rest:
            pats.append(pre + h[0] + "." * rest)
        else:
            pats += helper(bottom_of_hi, hi)
        return pats

    return _merge_full_blocks(helper(a, b))


def parse_exclusions(entries):
    """'1900-1999, 976' -> list of IOS patterns."""
    patterns = []
    for e in entries:
        e = str(e).strip()
        if not e:
            continue
        if "-" in e:
            a, b = (x.strip() for x in e.split("-", 1))
            patterns += range_to_patterns(a, b)
        elif e.isdigit():
            # bare prefix: block anything starting with it
            patterns.append(e + "T")
        else:
            raise ValidationError(f"can't parse exclusion {e!r} — use "
                                  "'1900-1999' or a prefix like '976'")
    return patterns


def _cidr_to_netmask(cidr):
    m = re.match(r"^(\d+\.\d+\.\d+\.\d+)/(\d+)$", cidr.strip())
    if not m:
        raise ValidationError(f"bad subnet {cidr!r} — use a.b.c.d/nn")
    plen = int(m.group(2))
    if not 0 <= plen <= 32:
        raise ValidationError(f"bad prefix length in {cidr!r}")
    mask = (0xffffffff << (32 - plen)) & 0xffffffff if plen else 0
    return m.group(1), ".".join(str((mask >> b) & 255) for b in (24, 16, 8, 0))


def generate_sip_trunk_support(parsed, cfg):
    """Provider-side plumbing for the SIP trunk: digest credentials,
    REGISTER (so the provider can reach us behind NAT for inbound), and
    static routes steering the provider's subnets out the chosen interface.
    Routes are tagged `name SIPTRUNK` so regeneration replaces them cleanly."""
    cmds, warnings = [], []
    user = (cfg.get("username") or "").strip()
    target = (cfg.get("target") or "").strip()

    # existing sip-ua block — so we only ever remove OUR lines (matched by
    # username/target); other entries, e.g. the UDM's, must survive
    m = re.search(r"^sip-ua[ \t]*\n((?: .*\n)*)", parsed.get("raw", ""), re.M)
    sipua = [ln.strip() for ln in (m.group(1).splitlines() if m else [])]
    our_auth = [s for s in sipua
                if user and s.startswith(f"authentication username {user} ")]
    our_creds = [s for s in sipua
                 if user and s.startswith(f"credentials username {user} ")]
    our_reg = [s for s in sipua
               if target and s.startswith("registrar ") and target in s]
    our_nat = [s for s in sipua if s.startswith("nat symmetric")]

    # remove previously generated routes
    for line in parsed.get("raw", "").splitlines():
        s = line.strip()
        if s.startswith("ip route ") and s.endswith(" name SIPTRUNK"):
            cmds.append("no " + s)

    if not cfg.get("enabled"):
        undo = our_auth + our_creds + our_reg + our_nat
        if undo:
            cmds += ["sip-ua"] + [" no " + s for s in undo] + ["exit"]
        if cmds:
            warnings.append("SIP trunk disabled — removed its routes/credentials")
        return cmds, warnings

    # routes: IOS won't take the 'dhcp' keyword after an interface, so the
    # caller resolves the DHCP default gateway (cfg["gateway"]) at apply time
    egress = (cfg.get("egress") or "").strip()
    gw = (cfg.get("gateway") or "").strip()
    subnets = [str(c).strip() for c in cfg.get("subnets") or []
               if str(c).strip()]
    if subnets and egress and not gw:
        warnings.append(
            f"couldn't learn a DHCP gateway on {egress} — provider routes "
            "NOT installed; check the interface has a lease and re-apply")
    else:
        # provider subnets (media) + resolved signaling addresses as /32s
        # (the SIP server's IP is often outside the published media ranges)
        dests = [_cidr_to_netmask(c) for c in subnets]
        dests += [(ip, "255.255.255.255")
                  for ip in cfg.get("signaling_ips") or []]
        for net, mask in dests:
            if egress and gw:
                cmds.append(f"ip route {net} {mask} {egress} {gw} "
                            "name SIPTRUNK")
            elif gw:
                cmds.append(f"ip route {net} {mask} {gw} name SIPTRUNK")
            else:
                cmds.append(f"ip route {net} {mask} dhcp name SIPTRUNK")
    if not (cfg.get("subnets") or []):
        warnings.append(
            "no provider subnets given — SIP traffic will follow the default "
            "route (the T1 at the show). Paste the provider's IP ranges to "
            "steer it out the internet interface.")

    # two-way RTP cut-through — proven necessary for audio through the
    # hotspot NAT (from the working UC520 config); idempotent, so always
    # emitted while the trunk is on
    cmds.append("voice rtp send-recv")

    if user and cfg.get("password"):
        realm = cfg.get("realm") or (target.split(":", 1)[1] if ":" in target
                                     else target)
        cmds.append("sip-ua")
        cmds.append(f" authentication username {user} "
                    f"password {cfg['password']} realm {realm}")
        # NAT traversal: symmetric RTP so the provider latches onto where
        # our audio really comes from (the SDP advertises a private IP)
        cmds.append(" nat symmetric role active")
        if cfg.get("register", True):
            # credentials = what the gateway REGISTERs as; registrar = where.
            # IOS keeps ONE plain registrar and silently IGNORES a re-issue
            # while any exists, so an old/changed line must be removed
            # first. IOS will also try to register every port-bound dial
            # peer's number there (harmless rejects, but noisy).
            # Short expiry = a REGISTER every minute, which doubles as the
            # NAT-pinhole keepalive on the hotspot.
            new_reg = f"registrar {target} expires 60"
            for s in [x for x in sipua if x.startswith("registrar ")]:
                if s == new_reg:
                    continue
                # 'no registrar' takes no target args (just the index, if any)
                tok = s.split()
                idx = tok[1] if len(tok) > 1 and tok[1].isdigit() else ""
                cmds.append((" no registrar " + idx).rstrip())
                if target not in s:
                    warnings.append(
                        f"removed existing '{s}' — IOS allows one registrar")
            cmds.append(f" credentials username {user} "
                        f"password {cfg['password']} realm {realm}")
            cmds.append(f" {new_reg}")
        else:
            undo = our_creds + our_reg
            cmds += [" no " + s for s in undo]
        cmds.append("exit")
    return cmds, warnings


RING_GROUP_ID = 20          # voice hunt-group for inbound outside calls
RING_PILOT = "5999"         # internal pilot the DID translates to
RING_TAGS = (920, 921, 922)  # inbound voip peers: +1DID / 1DID / DID


def parse_ring_group(raw):
    """Current inbound-ring membership, read straight from the router.
    Multi-member: the hunt-group list. Single: rule 991's direct target."""
    raw = (raw or "").replace("\r", "")
    m = re.search(rf"^voice hunt-group {RING_GROUP_ID} parallel\n"
                  r"((?: .*\n)*)", raw, re.M)
    if m:
        lm = re.search(r"^ list ([\d, ]+)$", m.group(1), re.M)
        if lm:
            return [x.strip() for x in lm.group(1).split(",") if x.strip()]
    tm = re.search(r"^voice translation-rule 991\n"
                   r" rule 1 /\S+/ /(\d+)/", raw, re.M)
    if tm and tm.group(1) != RING_PILOT:
        return [tm.group(1)]
    return []


def generate_ring_group(parsed, members, did):
    """Ring the listed extensions (in parallel) when an outside call
    arrives on the SIP trunk for `did`. Empty members = tear it down."""
    cmds, warnings = [], []
    raw = parsed.get("raw", "").replace("\r", "")
    members = list(dict.fromkeys(
        re.sub(r"\D", "", str(x)) for x in members))
    members = [x for x in members if x]

    # tear down previous artifacts; rebuild below if still wanted
    if re.search(rf"^voice hunt-group {RING_GROUP_ID} ", raw, re.M):
        cmds.append(f"no voice hunt-group {RING_GROUP_ID}")
    existing = {p["tag"] for p in parsed.get("dial_peers", [])}
    for tag in RING_TAGS:
        if tag in existing:
            cmds.append(f"no dial-peer voice {tag}")
    if re.search(r"^voice translation-profile DP-INBOUND-DID", raw, re.M):
        cmds.append("no voice translation-profile DP-INBOUND-DID")
    if re.search(r"^voice translation-rule 991\b", raw, re.M):
        cmds.append("no voice translation-rule 991")

    if not members:
        if cmds:
            warnings.append("inbound ring group removed — outside calls "
                            "to the DID will no longer ring inside")
        return cmds, warnings

    did = re.sub(r"\D", "", did or "")
    if len(did) < 10:
        raise ValidationError(
            "set the outbound caller ID (your provider phone number) in "
            "the SIP Trunk panel first — it's also the inbound number "
            "these calls arrive on")
    tail = did[-10:]

    if len(members) == 1:
        target = members[0]     # IOS drops single-entry hunt lists
    else:
        target = RING_PILOT
        if len(members) > 10:
            warnings.append(
                f"{len(members)} members — parallel ring groups blast at "
                "most 10 reliably; consider trimming the list")
        cmds += [f"voice hunt-group {RING_GROUP_ID} parallel",
                 f" pilot {RING_PILOT}",
                 f" list {','.join(members)}",
                 " timeout 40",
                 "exit"]
    cmds += ["voice translation-rule 991",
             rf" rule 1 /^\+1{tail}$/ /{target}/",
             f" rule 2 /^1{tail}$/ /{target}/",
             f" rule 3 /^{tail}$/ /{target}/",
             "exit",
             "voice translation-profile DP-INBOUND-DID",
             " translate called 991",
             "exit"]
    for tag, pat in zip(RING_TAGS, (f"+1{tail}", f"1{tail}", tail)):
        cmds += [f"dial-peer voice {tag} voip",
                 " description SIP trunk inbound ring group (dial plan)",
                 f" incoming called-number {pat}",
                 " translation-profile incoming DP-INBOUND-DID",
                 " session protocol sipv2",
                 " dtmf-relay rtp-nte",
                 " codec g711ulaw",
                 " no vad",
                 "exit"]
    return cmds, warnings


def generate_dial_plan(parsed, plan):
    """plan: {trunk_port, access_digit?, unknown_to_trunk?, exclusions?: []}
    Returns (commands, warnings)."""
    warnings = []
    trunk = (plan.get("trunk_port") or "").strip()
    if not re.match(r"^[\d/:.]+$", trunk):
        raise ValidationError(f"bad trunk port {trunk!r}")
    access = (plan.get("access_digit") or "").strip()
    if access and not re.match(r"^[0-9*#]{1,4}$", access):
        raise ValidationError("access digit must be 1-4 of 0-9*#")
    excl_patterns = parse_exclusions(plan.get("exclusions") or [])

    cmds = []

    # 1) wipe the app-owned tag range, then rebuild (the inbound ring
    #    group's peers are managed separately — leave them standing)
    existing = {p["tag"] for p in parsed.get("dial_peers", [])}
    for tag in sorted(existing):
        if TAG_OUTSIDE <= tag <= TAG_BLOCK_MAX and tag not in RING_TAGS:
            cmds.append(f"no dial-peer voice {tag}")

    # 2) inbound trunk peer: find peers bound to the trunk port that carry a
    #    wildcard destination-pattern and strip it (tag 901 takes over).
    inbound = None
    for p in parsed.get("dial_peers", []):
        if not (p.get("kind") == "pots" and p.get("incoming_called_number")):
            continue
        if p.get("port") == trunk:
            inbound = p
            if p.get("destination_pattern") and "." in p["destination_pattern"]:
                cmds += [f"dial-peer voice {p['tag']} pots",
                         " no destination-pattern", "exit"]
                warnings.append(
                    f"removed wildcard destination-pattern "
                    f"'{p['destination_pattern']}' from inbound trunk peer "
                    f"{p['tag']} — it was stealing calls meant for local "
                    "extensions; peer 901 handles unknown extensions now")
        elif not p.get("port") and p.get("destination_pattern") \
                and set(p["destination_pattern"]) <= set(".T"):
            # stale trunk peer that lost its port (e.g. after a pri-group
            # change): a port-less wildcard peer black-holes local calls
            if not TAG_OUTSIDE <= p["tag"] <= TAG_BLOCK_MAX and p["tag"] != 899:
                cmds.append(f"no dial-peer voice {p['tag']}")
                warnings.append(
                    f"deleted stale port-less wildcard dial peer {p['tag']} "
                    f"('{p['destination_pattern']}') — it was black-holing "
                    "calls to local extensions")
    if inbound is None:
        cmds += [f"dial-peer voice 899 pots",
                 " description inbound from trunk (dial plan)",
                 " incoming called-number .",
                 " direct-inward-dial",
                 f" port {trunk}",
                 " forward-digits all",
                 "exit"]
        warnings.append("no inbound trunk peer existed — created peer 899")

    # 3) blocked ranges first (they need huntstop so nothing falls through)
    tag = TAG_BLOCK_BASE
    for pat in excl_patterns:
        for full in ([access + pat] if access else []) + [pat]:
            if tag > TAG_BLOCK_MAX:
                raise ValidationError("too many exclusion patterns (max ~50)")
            cmds += [f"dial-peer voice {tag} pots",
                     f" description BLOCKED range (dial plan)",
                     f" destination-pattern {full}",
                     " huntstop",
                     " no sip-register",
                     "exit"]
            tag += 1

    # 4) outside line via access digit. Fixed-length patterns for the two
    #    standard NANP shapes route instantly on the last digit; the T
    #    pattern stays as catch-all for other lengths (with interdigit wait).
    #    With a SIP trunk enabled, VoIP peers take preference 0 and the T1
    #    peers become the fallback at preference 1.
    sip = plan.get("sip_trunk") or {}
    sip_on = bool(sip.get("enabled") and access)
    if sip_on:
        target = (sip.get("target") or "").strip()
        if not re.match(r"^(dns:[\w.-]+|ipv4:[\d.:]+)$", target):
            raise ValidationError(
                "SIP trunk target must look like dns:sip.telnyx.com "
                "or ipv4:1.2.3.4")
        # VoIP peers don't strip matched digits — translation rule drops
        # the access code before the call leaves for the provider
        cmds += [f"voice translation-rule 990",
                 f" rule 1 /^{re.escape(access)}/ //",
                 "exit",
                 "voice translation-profile DP-STRIP-ACCESS",
                 " translate called 990",
                 "exit"]
        # providers only originate calls whose caller ID is a number the
        # account owns — stamp it on every outbound trunk call
        cid = re.sub(r"\D", "", sip.get("caller_id") or "")
        if (sip.get("caller_id") or "").strip() and not (
                10 <= len(cid) <= 15):
            raise ValidationError(
                "outbound caller ID must be 10-15 digits (your provider "
                "phone number, e.g. 12197461977)")
        if not cid:
            warnings.append(
                "no outbound caller ID set — calls go out with the "
                "extension as caller number, which most providers reject "
                "('caller origination number is invalid')")
        for tag, pat, note in (
                (TAG_OUTSIDE + 10, f"{access}..........", "10 digits"),
                (TAG_OUTSIDE + 11, f"{access}1..........", "1+10 digits")):
            cmds += [f"dial-peer voice {tag} voip",
                     f" description SIP trunk outbound {note} (dial plan)",
                     f" destination-pattern {pat}",
                     " translation-profile outgoing DP-STRIP-ACCESS",
                     " session protocol sipv2",
                     f" session target {target}"]
            if cid:
                cmds.append(f" clid network-number {cid}")
            cmds += [" dtmf-relay rtp-nte",
                     " codec g711ulaw",
                     " no vad",
                     "exit"]
        warnings.append(
            "SIP trunk is primary for outside calls; T1 is fallback "
            "(credentials and provider routes come from the SIP Trunk panel)")
    t1_pref = " preference 1" if sip_on else None
    if access:
        for tag, pat, desc in (
                (TAG_OUTSIDE, f"{access}T", f"outside line: dial {access} + number"),
                (TAG_OUTSIDE + 2, f"{access}..........", f"outside line {access}+10 digits, no wait"),
                (TAG_OUTSIDE + 3, f"{access}1..........", f"outside line {access}+1+10 digits, no wait")):
            cmds += [f"dial-peer voice {tag} pots",
                     f" description {desc} (dial plan)",
                     f" destination-pattern {pat}"]
            if t1_pref:
                cmds.append(t1_pref)
            cmds += [f" port {trunk}", " no sip-register", "exit"]
        # the explicit access digit is stripped automatically by IOS on the
        # POTS peers, so the T1 sees just the dialed number

    # 5) unknown 4-digit extensions -> trunk, at low preference so any
    #    locally-defined extension (analog or SIP) always wins.
    #    The first digit must EXCLUDE the access digit: otherwise "....."
    #    completes at 4 digits and swallows outside-line dialing mid-number.
    if plan.get("unknown_to_trunk", True):
        first = "."
        if len(access) == 1 and access.isdigit():
            rest = [d for d in "0123456789" if d != access]
            # compress into ranges for a tidy class like [0-68-9]
            parts, i = [], 0
            while i < len(rest):
                j = i
                while j + 1 < len(rest) and int(rest[j + 1]) == int(rest[j]) + 1:
                    j += 1
                parts.append(rest[i] if i == j else f"{rest[i]}-{rest[j]}")
                i = j + 1
            first = "[" + "".join(parts) + "]"
        elif access:
            warnings.append(
                f"access code {access!r} is multi-digit/symbolic — the unknown-"
                "extension wildcard cannot exclude it; extensions starting with "
                f"'{access[0]}' may conflict with outside dialing")
        cmds += [f"dial-peer voice {TAG_UNKNOWN} pots",
                 " description unknown 4-digit extensions -> trunk (dial plan)",
                 f" destination-pattern {first}...",
                 " preference 5",
                 f" port {trunk}",
                 " forward-digits all",
                 " no sip-register",
                 "exit"]

    return cmds, warnings
