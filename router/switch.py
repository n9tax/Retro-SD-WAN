"""Catalyst switch support: parse port/PoE/VLAN state, generate port config.

Targets IOS-XE Catalysts (3850 etc.) but the formats go back to CatOS-era IOS.
"""
import re

from .generate import ValidationError

STATUS_WORDS = ("connected", "notconnect", "notconnec", "disabled", "err-disabled",
                "monitoring", "suspended", "inactive", "faulty")


def parse_interface_status(text):
    """Parse `show interface status`. Returns {port: {...}}."""
    ports = {}
    for line in text.splitlines():
        line = line.rstrip()
        m = re.match(
            r"^(\S+)\s+(.*?)\s*(" + "|".join(STATUS_WORDS) + r")\s+"
            r"(\S+)\s+(\S+)\s+(\S+)\s*(.*)$", line)
        if not m:
            continue
        port = m.group(1)
        if not re.match(r"^(Gi|Fa|Te|Tw|Fo|Twe|Ap|Po)", port):
            continue
        ports[port] = {
            "port": port,
            "name": m.group(2).strip(),
            "status": m.group(3),
            "vlan": m.group(4),        # number, "trunk", or "routed"
            "duplex": m.group(5),
            "speed": m.group(6),
            "type": m.group(7).strip(),
        }
    return ports


def parse_power_inline(text):
    """Parse `show power inline`. Returns {interface: {...}}."""
    poe = {}
    for line in text.splitlines():
        m = re.match(
            r"^(Gi|Fa|Te|Tw)(\S+)\s+(auto|static|never)\s+"
            r"(on|off|faulty|power-deny|errdisable)\s+([\d.]+)\s+(.*?)\s+(\S+)\s+([\d.]+)\s*$",
            line.rstrip())
        if not m:
            continue
        iface = m.group(1) + m.group(2)
        poe[iface] = {
            "poe_admin": m.group(3),
            "poe_oper": m.group(4),
            "poe_power": float(m.group(5)),
            "poe_device": m.group(6).strip(),
            "poe_class": m.group(7),
            "poe_max": float(m.group(8)),
        }
    return poe


def parse_vlan_brief(text):
    """Parse `show vlan brief`. Returns [{id, name, status}]."""
    vlans = []
    for line in text.splitlines():
        m = re.match(r"^(\d+)\s+(\S+)\s+(active|suspended|act/unsup)", line)
        if m:
            vlans.append({"id": int(m.group(1)), "name": m.group(2),
                          "status": m.group(3)})
    return vlans


# CDP reports long interface names, LLDP short ones; the map matches the two
# after running both through short_ifname, so every family needs an entry.
_IF_SHORT = [("GigabitEthernet", "Gi"), ("TenGigabitEthernet", "Te"),
             ("FastEthernet", "Fa"), ("TwoGigabitEthernet", "Tw"),
             ("TwentyFiveGigE", "Twe"), ("FortyGigabitEthernet", "Fo"),
             ("HundredGigE", "Hu"), ("AppGigabitEthernet", "Ap"),
             ("Port-channel", "Po"), ("Ethernet", "Eth"),
             ("Serial", "Se"), ("Loopback", "Lo"), ("Tunnel", "Tu"),
             ("Multilink", "Mu"), ("Dialer", "Di")]


def short_ifname(name):
    for long, short in _IF_SHORT:
        if name.startswith(long):
            return short + name[len(long):]
    return name


def parse_cdp_all(detail_text):
    """`show cdp neighbors detail` -> {short local port: 'device (platform)'}."""
    out = {}
    for block in detail_text.split("-------------------------"):
        dev = re.search(r"Device ID:\s*(\S+)", block)
        port = re.search(r"Interface:\s*(\S+?),", block)
        platform = re.search(r"Platform:\s*([^,]+),", block)
        if dev and port:
            name = dev.group(1).split(".")[0]
            plat = platform.group(1).strip() if platform else ""
            out[short_ifname(port.group(1))] = f"{name} ({plat})" if plat else name
    return out


def merge_ports(status_map, poe_map):
    """Join interface-status rows with PoE rows (short names match)."""
    out = []
    for port, p in status_map.items():
        row = dict(p)
        row.update(poe_map.get(port, {}))
        out.append(row)

    def sortkey(r):
        nums = [int(x) for x in re.findall(r"\d+", r["port"])]
        return (r["port"][:2], nums)
    return sorted(out, key=sortkey)


PORT_RE = re.compile(r"^[A-Za-z-]+\d+(/\d+)*(\.\d+)?$")


VLAN_LIST_RE = re.compile(r"^(all|none|[\d,\-]+)$")


def generate_port_commands(port, changes):
    """changes: any of
       enabled: bool          -> [no] shutdown
       poe: "auto"|"never"|"static"  -> power inline ...
       mode: "access"|"trunk" -> switchport mode (trunk supports
                                 native_vlan and allowed_vlans)
       vlan: int              -> access vlan (implies access mode)
       description: str|""    -> description / no description
    """
    if not PORT_RE.match(port):
        raise ValidationError(f"bad interface name {port!r}")
    cmds = [f"interface {port}"]
    if "description" in changes:
        d = (changes["description"] or "").strip()
        cmds.append(f" description {d}" if d else " no description")
    mode = changes.get("mode")
    if mode == "trunk":
        cmds.append(" switchport mode trunk")
        nv = changes.get("native_vlan")
        if nv not in (None, ""):
            nv = int(nv)
            if not 1 <= nv <= 4094:
                raise ValidationError("native vlan must be 1-4094")
            cmds.append(f" switchport trunk native vlan {nv}")
        av = str(changes.get("allowed_vlans") or "").strip().lower()
        if av:
            if not VLAN_LIST_RE.match(av):
                raise ValidationError(
                    "allowed vlans must be like 1,10,2000-2010 or 'all'")
            if av == "all":
                # back to the default (all VLANs) — works on every IOS,
                # unlike the 'all' keyword
                cmds.append(" no switchport trunk allowed vlan")
            else:
                cmds.append(f" switchport trunk allowed vlan {av}")
    elif mode == "access" or changes.get("vlan") not in (None, "", "trunk", "routed"):
        cmds.append(" switchport mode access")
        if changes.get("vlan") not in (None, "", "trunk", "routed"):
            vlan = int(changes["vlan"])
            if not 1 <= vlan <= 4094:
                raise ValidationError("vlan must be 1-4094")
            cmds.append(f" switchport access vlan {vlan}")
    if changes.get("poe") in ("auto", "never", "static"):
        cmds.append(f" power inline {changes['poe']}")
    if "enabled" in changes:
        cmds.append(" no shutdown" if changes["enabled"] else " shutdown")
    cmds.append("exit")
    if len(cmds) <= 2:
        raise ValidationError("no changes requested")
    return cmds


def shut_message(text):
    """The message as the setting keeps it; empty switches this off."""
    text = " ".join(str(text or "").split())
    if len(text) > 60 or not text.isprintable() or "?" in text or "|" in text:
        raise ValidationError("the message can have up to 60 characters, without ? and |")
    return text


def shut_description(running, closing, typed, message, earlier=(), keep_old=True):
    """What a port's description becomes when it is shut or enabled: the
    message goes in front ("UNUSED | printer") and comes off again; without
    keep_old it replaces what was there. None = as it is. running: `show running-config interface X`; typed: a description given
    along with it, which wins; earlier: messages used before this one."""
    have = re.search(r"(?m)^ description (.*?)\s*$", running.replace("\r", ""))
    have = have.group(1) if have else ""
    was_shut = bool(re.search(r"(?m)^ shutdown\s*$", running))
    if closing == was_shut or (typed is not None and typed.strip() != have):
        return None
    rest = have
    for m in [message, *earlier]:
        if m and (have == m or have.startswith(m + " | ")):
            rest = have[len(m) + 3:]
            break
    want = rest
    if closing:
        if not message:
            return None
        want = f"{message} | {rest}"[:200].rstrip() if rest and keep_old else message
    return want if want != have else None


def generate_vlan_commands(vlan_id, name=None, delete=False):
    vlan_id = int(vlan_id)
    if not 1 <= vlan_id <= 4094:
        raise ValidationError("vlan must be 1-4094")
    if delete:
        return [f"no vlan {vlan_id}"]
    cmds = [f"vlan {vlan_id}"]
    if name:
        cmds.append(f" name {name}")
    cmds.append("exit")
    return cmds


# ---------------- trunk allowed-vlan upkeep ----------------

def expand_vlan_list(s):
    """'1,10,20-22' -> {1,10,20,21,22}. all/1-4094/'' -> None (everything)."""
    s = (s or "").strip().lower()
    if s in ("", "all", "1-4094"):
        return None
    if s == "none":
        return set()
    out = set()
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


def parse_trunk_allowed(text):
    """`show interfaces trunk` -> {short port: allowed-vlans string} from
    the 'Vlans allowed on trunk' table (operational trunks only)."""
    out, in_allowed = {}, False
    for line in text.replace("\r", "").splitlines():
        s = line.rstrip()
        if s.startswith("Port") and "Vlans allowed on trunk" in s:
            in_allowed = True
            continue
        if in_allowed:
            m = re.match(r"^(\S+)\s+([\d,\-]+|none|all)$", s.strip())
            if m:
                out[m.group(1)] = m.group(2)
            elif not s.strip() or s.startswith("Port"):
                in_allowed = False
    return out


def generate_trunk_vlan_add(trunk_allowed, vlan_id, skip_port=None):
    """Allow vlan_id on every trunk whose explicit allowed list is missing
    it (trunks allowing everything need nothing). Returns (cmds, ports)."""
    vlan_id = int(vlan_id)
    skip = short_ifname(skip_port or "")
    cmds, updated = [], []
    for port, allowed in sorted(trunk_allowed.items()):
        if skip and short_ifname(port) == skip:
            continue
        vset = expand_vlan_list(allowed)
        if vset is None or vlan_id in vset:
            continue
        cmds += [f"interface {port}",
                 f" switchport trunk allowed vlan add {vlan_id}",
                 "exit"]
        updated.append(port)
    return cmds, updated
