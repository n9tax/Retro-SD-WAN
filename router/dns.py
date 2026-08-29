"""IOS DNS server configuration.

A Cisco router makes a perfectly good small-site DNS server: `ip dns
server` answers queries, `ip host` entries are its static records, and
`ip name-server` forwards anything it doesn't know. Optionally
`ip dns primary` makes it authoritative for a zone, which is what stops
it forwarding queries for names it *should* own.
"""
import re

from .generate import ValidationError

# a DNS label: letters/digits/hyphen, not starting or ending with hyphen
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOSTNAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")
IP_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")


def _valid_ip(s):
    if not IP_RE.match(s or ""):
        return False
    return all(0 <= int(o) <= 255 for o in s.split("."))


def _check_name(name):
    name = (name or "").strip().rstrip(".")
    if not name or len(name) > 253 or not HOSTNAME_RE.match(name):
        raise ValidationError(
            f"{name!r} is not a valid host name (letters, digits and "
            "hyphens, dots between labels)")
    return name


def generate_dns_commands(current, desired):
    """Server settings: on/off, local domain, forwarders, lookup source.

    desired: {enabled?, domain?, name_servers?: [ip], lookup?,
              source_interface?, primary_zones?: [{zone, ns, mailbox}]}
    Anything omitted is left alone.
    """
    cur = current or {}
    cmds, warnings = [], []

    if desired.get("enabled") is not None:
        want = bool(desired["enabled"])
        if want != bool(cur.get("server")):
            cmds.append("ip dns server" if want else "no ip dns server")

    if desired.get("lookup") is not None:
        want = bool(desired["lookup"])
        if want != bool(cur.get("lookup", True)):
            cmds.append("ip domain lookup" if want else "no ip domain lookup")

    if "domain" in desired:
        dom = (desired.get("domain") or "").strip().rstrip(".")
        if dom:
            _check_name(dom)
            if dom != (cur.get("domain") or ""):
                cmds.append(f"ip domain name {dom}")
        elif cur.get("domain"):
            cmds.append(f"no ip domain name {cur['domain']}")

    if desired.get("name_servers") is not None:
        want = []
        for ip in desired["name_servers"]:
            ip = (ip or "").strip()
            if not ip:
                continue
            if not _valid_ip(ip):
                raise ValidationError(f"forwarder {ip!r} is not an IPv4 address")
            if ip not in want:
                want.append(ip)
        if len(want) > 6:
            warnings.append("IOS uses at most 6 name-servers; extras ignored")
        have = list(cur.get("name_servers") or [])
        for ip in have:
            if ip not in want:
                cmds.append(f"no ip name-server {ip}")
        for ip in want:
            if ip not in have:
                cmds.append(f"ip name-server {ip}")

    if "source_interface" in desired:
        src = (desired.get("source_interface") or "").strip()
        if src and src != (cur.get("source_interface") or ""):
            cmds.append(f"ip domain lookup source-interface {src}")
        elif not src and cur.get("source_interface"):
            cmds.append("no ip domain lookup source-interface "
                        + cur["source_interface"])

    if desired.get("primary_zones") is not None:
        have = {z["zone"]: z for z in (cur.get("primary_zones") or [])}
        want = {}
        for z in desired["primary_zones"]:
            zone = _check_name(z.get("zone"))
            ns = _check_name(z.get("ns") or f"ns.{zone}")
            # SOA mailbox: IOS wants it dotted, e.g. admin.example.com
            mbox = _check_name(z.get("mailbox") or f"admin.{zone}")
            want[zone] = {"zone": zone, "ns": ns, "mailbox": mbox}
        for zone in have:
            if zone not in want:
                cmds.append(f"no ip dns primary {zone}")
        for zone, z in want.items():
            old = have.get(zone)
            if not old or old.get("ns") != z["ns"] \
                    or old.get("mailbox") != z["mailbox"]:
                cmds.append(f"ip dns primary {zone} soa {z['ns']} "
                            f"{z['mailbox']}")

    if desired.get("enabled") and not (desired.get("primary_zones")
                                       or cur.get("primary_zones")):
        warnings.append(
            "no authoritative zone configured — the router answers from its "
            "ip host table and forwards everything else. Add a primary zone "
            "if it should own a domain outright.")
    return cmds, warnings


def generate_host_commands(current_hosts, desired_hosts, replace=False):
    """Diff `ip host` records.

    desired_hosts: [{name, ips: [ip], delete?}]
    replace=True removes any existing record not in the desired list —
    used by the bulk import so the table matches what you submitted.
    """
    cmds, warnings = [], []
    have = {h["name"].lower(): h for h in (current_hosts or [])}
    seen = set()

    for h in desired_hosts or []:
        name = _check_name(h.get("name"))
        seen.add(name.lower())
        if h.get("delete"):
            if name.lower() in have:
                cmds.append(f"no ip host {name}")
            continue
        ips = []
        for ip in h.get("ips") or ([h["ip"]] if h.get("ip") else []):
            ip = (ip or "").strip()
            if not ip:
                continue
            if not _valid_ip(ip):
                raise ValidationError(
                    f"{name}: {ip!r} is not an IPv4 address")
            if ip not in ips:
                ips.append(ip)
        if not ips:
            raise ValidationError(f"{name}: at least one IP address required")
        if len(ips) > 8:
            warnings.append(f"{name}: IOS stores up to 8 addresses per host")
            ips = ips[:8]
        old = have.get(name.lower())
        if not old or old.get("ips") != ips:
            # re-issuing replaces the record; no need to delete first
            cmds.append(f"ip host {name} " + " ".join(ips))

    if replace:
        for name, h in have.items():
            if name not in seen:
                cmds.append(f"no ip host {h['name']}")

    if not cmds:
        warnings.append("host table already matches")
    return cmds, warnings


def hosts_from_text(text, domain=None):
    """Parse a bulk paste into host records.

    Accepts `name ip`, `ip name` (hosts-file order), commas or whitespace,
    and ignores blank lines and #comments. A bare name with no dots gets
    the local domain appended when one is given.
    """
    out = []
    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [p for p in re.split(r"[,\s]+", line) if p]
        if len(parts) < 2:
            raise ValidationError(f"line {lineno}: need a name and an address")
        if _valid_ip(parts[0]):          # hosts-file order: ip name [name...]
            ip, names = parts[0], parts[1:]
        else:                            # name ip [ip...]
            names, ip = [parts[0]], None
            ips = [p for p in parts[1:] if _valid_ip(p)]
            if not ips:
                raise ValidationError(
                    f"line {lineno}: no valid IPv4 address found")
            for n in names:
                out.append({"name": _qualify(n, domain), "ips": ips})
            continue
        for n in names:
            out.append({"name": _qualify(n, domain), "ips": [ip]})
    return out


def _qualify(name, domain):
    name = (name or "").strip().rstrip(".")
    if domain and "." not in name:
        return f"{name}.{domain.strip().rstrip('.')}"
    return name
