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


_IF_SHORT = [("GigabitEthernet", "Gi"), ("TenGigabitEthernet", "Te"),
             ("FastEthernet", "Fa"), ("TwoGigabitEthernet", "Tw"),
             ("Port-channel", "Po")]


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
