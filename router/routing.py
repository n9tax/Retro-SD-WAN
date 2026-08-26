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
