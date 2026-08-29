"""Generators for static routes and the distance-vector / path-vector
routing protocols (EIGRP, RIP, BGP). OSPF keeps its own richer editor in
generate.py; these follow the same diff-and-apply shape.
"""
import ipaddress
import re

from .generate import ValidationError


def _ip(s):
    try:
        ipaddress.ip_address(s)
        return True
    except (ValueError, TypeError):
        return False


def _mask_ok(m):
    try:
        return str(ipaddress.ip_address(m)) == m and \
            bin(int(ipaddress.ip_address(m))).count("0", 2) in range(0, 33) \
            and re.match(r"1*0*$", bin(int(ipaddress.ip_address(m)))[2:].zfill(32))
    except (ValueError, TypeError):
        return False


def static_route_command(route, delete=False):
    """One `ip route` line from {network, mask, next_hop?, interface?,
    distance?, name?, permanent?}."""
    net = (route.get("network") or "").strip()
    mask = (route.get("mask") or "").strip()
    if not _ip(net):
        raise ValidationError(f"bad network {net!r}")
    if not _ip(mask):
        raise ValidationError(f"bad mask {mask!r}")
    iface = (route.get("interface") or "").strip()
    nh = (route.get("next_hop") or "").strip()
    if not iface and not nh:
        raise ValidationError("a static route needs a next hop, an "
                              "interface, or both")
    if nh and not _ip(nh):
        raise ValidationError(f"next hop {nh!r} is not an IPv4 address")
    parts = ["ip", "route", net, mask]
    if iface:
        parts.append(iface)
    if nh:
        parts.append(nh)
    if route.get("distance"):
        d = int(route["distance"])
        if not 1 <= d <= 255:
            raise ValidationError("administrative distance must be 1-255")
        parts.append(str(d))
    if route.get("name"):
        nm = re.sub(r"\s+", "-", str(route["name"]).strip())[:40]
        parts += ["name", nm]
    if route.get("permanent"):
        parts.append("permanent")
    line = " ".join(parts)
    return ("no " + line) if delete else line


def _asn_ok(a, lo=1, hi=65535):
    try:
        return lo <= int(a) <= hi
    except (TypeError, ValueError):
        return False


def generate_eigrp_commands(current, desired):
    """desired: {asn, delete?, networks: [str], no_auto_summary?,
    router_id?, redistribute: [str], passive_interfaces: [str]}"""
    warnings = []
    asn = str(desired.get("asn", "")).strip()
    if not _asn_ok(asn):
        raise ValidationError("EIGRP AS number must be 1-65535")
    if desired.get("delete"):
        return [f"no router eigrp {asn}"], warnings
    cur = current or {"networks": [], "no_auto_summary": False,
                      "redistribute": [], "passive_interfaces": [],
                      "eigrp_router_id": None}
    cmds = [f"router eigrp {asn}"]
    rid = (desired.get("router_id") or "").strip()
    if rid and rid != cur.get("eigrp_router_id"):
        if not _ip(rid):
            raise ValidationError("EIGRP router-id must be an IPv4 address")
        cmds.append(f" eigrp router-id {rid}")
    _sync_list(cmds, "network", cur["networks"], desired.get("networks"))
    if desired.get("no_auto_summary") is not None:
        want = bool(desired["no_auto_summary"])
        if want and not cur["no_auto_summary"]:
            cmds.append(" no auto-summary")
        elif not want and cur["no_auto_summary"]:
            cmds.append(" auto-summary")
    _sync_list(cmds, "redistribute", cur["redistribute"],
               desired.get("redistribute"))
    _sync_list(cmds, "passive-interface", cur["passive_interfaces"],
               desired.get("passive_interfaces"))
    if len(cmds) == 1:
        warnings.append("no changes for EIGRP " + asn)
    return cmds, warnings


def generate_rip_commands(current, desired):
    """desired: {delete?, version?, networks, no_auto_summary?,
    redistribute, passive_interfaces}"""
    warnings = []
    if desired.get("delete"):
        return ["no router rip"], warnings
    cur = current or {"version": None, "networks": [],
                      "no_auto_summary": False, "redistribute": [],
                      "passive_interfaces": []}
    cmds = ["router rip"]
    v = str(desired.get("version") or "").strip()
    if v and v != (cur.get("version") or ""):
        if v not in ("1", "2"):
            raise ValidationError("RIP version must be 1 or 2")
        cmds.append(f" version {v}")
    _sync_list(cmds, "network", cur["networks"], desired.get("networks"))
    if desired.get("no_auto_summary") is not None:
        want = bool(desired["no_auto_summary"])
        if want and not cur["no_auto_summary"]:
            cmds.append(" no auto-summary")
        elif not want and cur["no_auto_summary"]:
            cmds.append(" auto-summary")
    _sync_list(cmds, "redistribute", cur["redistribute"],
               desired.get("redistribute"))
    _sync_list(cmds, "passive-interface", cur["passive_interfaces"],
               desired.get("passive_interfaces"))
    if len(cmds) == 1:
        warnings.append("no changes for RIP")
    return cmds, warnings


def generate_bgp_commands(current, desired):
    """desired: {asn, delete?, router_id?, neighbors: [{ip, remote_as,
    description?, delete?}], networks: [str], redistribute: [str]}"""
    warnings = []
    asn = str(desired.get("asn", "")).strip()
    if not _asn_ok(asn, 1, 4294967295):
        raise ValidationError("BGP AS number must be 1-4294967295")
    if desired.get("delete"):
        return [f"no router bgp {asn}"], warnings
    cur = current or {"router_id": None, "neighbors": [], "networks": [],
                      "redistribute": []}
    cmds = [f"router bgp {asn}"]
    rid = (desired.get("router_id") or "").strip()
    if rid and rid != cur.get("router_id"):
        if not _ip(rid):
            raise ValidationError("BGP router-id must be an IPv4 address")
        cmds.append(f" bgp router-id {rid}")
    cur_nbrs = {n["ip"]: n for n in cur.get("neighbors", [])}
    for nb in desired.get("neighbors", []):
        ip = (nb.get("ip") or "").strip()
        if not _ip(ip):
            raise ValidationError(f"neighbor {ip!r} is not an IPv4 address")
        if nb.get("delete"):
            if ip in cur_nbrs:
                cmds.append(f" no neighbor {ip}")
            continue
        ras = str(nb.get("remote_as", "")).strip()
        if not _asn_ok(ras, 1, 4294967295):
            raise ValidationError(f"neighbor {ip}: remote-as must be a number")
        existing = cur_nbrs.get(ip)
        if not existing or existing.get("remote_as") != ras:
            cmds.append(f" neighbor {ip} remote-as {ras}")
        desc = (nb.get("description") or "").strip()
        if desc and (not existing or existing.get("description") != desc):
            cmds.append(f" neighbor {ip} description {desc}")
    _sync_list(cmds, "network", cur["networks"], desired.get("networks"))
    _sync_list(cmds, "redistribute", cur["redistribute"],
               desired.get("redistribute"))
    if len(cmds) == 1:
        warnings.append("no changes for BGP " + asn)
    return cmds, warnings


def _sync_list(cmds, keyword, current, desired):
    """Add/remove `<keyword> <value>` lines to match `desired` against
    `current`. desired=None means 'leave alone'."""
    if desired is None:
        return
    cur = set(current or [])
    des = set(v.strip() for v in desired if v and v.strip())
    for v in sorted(des - cur):
        cmds.append(f" {keyword} {v}")
    for v in sorted(cur - des):
        cmds.append(f" no {keyword} {v}")


# ---------- reading the live table into structure ----------

# first letter of the route code -> which group it belongs in
_CODE_GROUP = {"C": "connected", "L": "connected", "S": "static",
               "O": "ospf", "D": "eigrp", "R": "rip", "B": "bgp",
               "i": "isis", "M": "mobile", "N": "nat", "P": "periodic",
               "U": "user-static", "+": "replicated"}

_HOP_RE = re.compile(
    r"\[(\d+)/(\d+)\]\s+via\s+(\d+\.\d+\.\d+\.\d+)"
    r"(?:,\s*([0-9dwhms:]+))?(?:,\s*([A-Za-z][\w./:-]+))?")
_DIRECT_RE = re.compile(r"is directly connected(?:,\s*([\w./:-]+))?")
_PREFIX_RE = re.compile(r"^(\d+\.\d+\.\d+\.\d+)(?:/(\d+))?$")


def parse_route_table(text):
    """`show ip route` -> [{prefix, code, group, hops:[...], default}].

    Handles the subnet-header lines ('10.0.0.0/8 is variably subnetted'),
    ECMP continuation lines (a bare '[AD/metric] via ...' under the entry
    that owns it), and 'is directly connected'.
    """
    routes = []
    parent_mask = None
    for raw in (text or "").replace("\r", "").splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s or s.startswith(("Codes:", "Gateway of last resort",
                                  "Routing Table:")):
            continue
        # continuation: an extra hop for the previous route
        if s.startswith("["):
            m = _HOP_RE.search(s)
            if m and routes:
                routes[-1]["hops"].append(_hop(m))
            continue
        # codes-legend continuation lines are prose ("       ia - IS-IS ...")
        if " - " in s and not _HOP_RE.search(s) and "connected" not in s:
            continue
        toks = s.split()
        codes = []
        i = 0
        while i < len(toks) and not _PREFIX_RE.match(toks[i]):
            codes.append(toks[i])
            i += 1
        if i >= len(toks):
            continue
        prefix = toks[i]
        rest = " ".join(toks[i + 1:])
        if not codes:
            # '10.0.0.0/8 is variably subnetted, ...' — remember the classful
            # mask so bare child prefixes without /len can inherit context
            mm = re.match(r"is (?:variably )?subnetted", rest)
            if mm:
                parent_mask = prefix
            continue
        code = " ".join(codes)
        entry = {
            "prefix": prefix,
            "code": code.replace("*", "").strip() or code,
            "group": _CODE_GROUP.get(code[0], "other"),
            "default": "*" in code,
            "hops": [],
        }
        dm = _DIRECT_RE.search(rest)
        if dm:
            entry["hops"].append({"via": None, "interface": dm.group(1),
                                  "ad": 0, "metric": 0, "age": None})
        for m in _HOP_RE.finditer(rest):
            entry["hops"].append(_hop(m))
        routes.append(entry)
    return routes


def _hop(m):
    return {"ad": int(m.group(1)), "metric": int(m.group(2)),
            "via": m.group(3), "age": m.group(4),
            "interface": m.group(5)}


# ---------- interface metrics: the knobs that steer traffic ----------

_IF_HEAD_RE = re.compile(r"^(\S+) is ([\w ]+), line protocol is (\S+)")
_IF_BW_RE = re.compile(r"BW (\d+) [KM]bit(?:/sec)?, DLY (\d+) usec")

_ABBREV = [("GigabitEthernet", "Gi"), ("FastEthernet", "Fa"),
           ("TenGigabitEthernet", "Te"), ("Port-channel", "Po"),
           ("Ethernet", "Et"), ("Serial", "Se"), ("Loopback", "Lo"),
           ("Tunnel", "Tu"), ("Vlan", "Vl"), ("Multilink", "Mu"),
           ("Dialer", "Di"), ("BVI", "BV")]


def expand_ifname(short):
    """'Gi0/1' -> 'GigabitEthernet0/1' (ospf brief prints abbreviations)."""
    m = re.match(r"^([A-Za-z-]+)([\d/.:]+)$", short or "")
    if not m:
        return short
    for full, ab in _ABBREV:
        if m.group(1) in (ab, full):
            return full + m.group(2)
    return short


def parse_interface_metrics(show_interfaces):
    """`show interfaces` -> {name: {bandwidth_kbit, delay_usec, oper}}.

    BW/DLY here are the *effective* values (defaults included), which is
    what routing protocols actually use.
    """
    out = {}
    cur = None
    for line in (show_interfaces or "").replace("\r", "").splitlines():
        m = _IF_HEAD_RE.match(line)
        if m:
            cur = m.group(1)
            out[cur] = {"oper": m.group(3)}
            continue
        if cur:
            b = _IF_BW_RE.search(line)
            if b:
                bw = int(b.group(1))
                if "Mbit" in line.split("DLY")[0]:
                    bw *= 1000
                out[cur]["bandwidth_kbit"] = bw
                out[cur]["delay_usec"] = int(b.group(2))
    return out


def parse_ospf_costs(brief):
    """`show ip ospf interface brief` -> {full-ifname: cost}."""
    out = {}
    for line in (brief or "").replace("\r", "").splitlines():
        parts = line.split()
        if len(parts) >= 6 and re.match(r"^[A-Za-z]", parts[0]) \
                and parts[0] != "Interface" and parts[4].isdigit():
            out[expand_ifname(parts[0])] = int(parts[4])
    return out


def interface_metric_commands(iface, desired):
    """Tune one interface's routing inputs.

    desired: {bandwidth_kbit?, delay_usec?, ospf_cost?} — a null/empty
    value means 'back to default' (no bandwidth / no delay / no ip ospf
    cost). Delay is entered in microseconds; the IOS `delay` command
    takes tens of microseconds.
    """
    if not re.match(r"^[A-Za-z][\w./:-]+$", iface or ""):
        raise ValidationError(f"bad interface name {iface!r}")
    cmds = [f"interface {iface}"]
    warnings = []
    if "bandwidth_kbit" in desired:
        v = desired["bandwidth_kbit"]
        if v in (None, "", 0):
            cmds.append(" no bandwidth")
        else:
            v = int(v)
            if not 1 <= v <= 10_000_000:
                raise ValidationError("bandwidth is 1..10000000 kbit")
            cmds.append(f" bandwidth {v}")
    if "delay_usec" in desired:
        v = desired["delay_usec"]
        if v in (None, "", 0):
            cmds.append(" no delay")
        else:
            v = int(v)
            if v % 10:
                warnings.append(f"delay rounds to tens of usec; using {v // 10 * 10}")
            v //= 10
            if not 1 <= v <= 16_777_215:
                raise ValidationError("delay is 10..167772150 usec")
            cmds.append(f" delay {v}")
    if "ospf_cost" in desired:
        v = desired["ospf_cost"]
        if v in (None, "", 0):
            cmds.append(" no ip ospf cost")
        else:
            v = int(v)
            if not 1 <= v <= 65535:
                raise ValidationError("ospf cost is 1..65535")
            cmds.append(f" ip ospf cost {v}")
    if len(cmds) == 1:
        raise ValidationError("nothing to change")
    cmds.append("exit")
    return cmds, warnings
