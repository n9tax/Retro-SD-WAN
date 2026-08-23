"""Generate IOS command sequences from desired state, diffed against parsed state.

The T1 generator takes a "desired" description of one controller:
{
  "controller": "0/3/0",
  "framing": "esf", "linecode": "b8zs",
  "clock_source": "line", "cablelength": "short 220",
  "allocations": [
    {"type": "pri", "timeslots": "1-24",
     "switch_type": "primary-ni", "protocol_emulate": "network",
     "incoming_voice": true, "trunk_group": "0",
     "ip": {"address": "192.168.5.1", "mask": "255.255.255.0"}},
    {"type": "ds0", "id": 1, "timeslots": "13-18", "signaling": "e&m-wink-start"},
    {"type": "data", "id": 5, "timeslots": "19-23", "speed": 64,
     "encapsulation": "ppp", "ip": {"address": "10.9.9.1", "mask": "255.255.255.0"},
     "description": "point to point data"}
  ]
}
and produces the command list to get there from the current parsed controller.
"""
from .parser import parse_timeslots, format_timeslots

DS0_SIGNALING_TYPES = [
    "e&m-immediate-start", "e&m-wink-start", "e&m-delay-dial",
    "fxs-loop-start", "fxs-ground-start",
    "fxo-loop-start", "fxo-ground-start",
    "fgd-eana", "none",
]

PRI_SWITCH_TYPES = [
    "primary-ni", "primary-4ess", "primary-5ess", "primary-dms100",
    "primary-net5", "primary-qsig", "primary-ntt",
]


class ValidationError(Exception):
    pass


def _serial_iface(controller_id, channel):
    return f"Serial{controller_id}:{channel}"


def validate_t1(desired):
    """Sanity-check a desired T1 layout. Returns (warnings, normalized)."""
    warnings = []
    allocations = desired.get("allocations", [])
    used = {}
    pri_count = 0
    ids_seen = set()

    for alloc in allocations:
        atype = alloc.get("type")
        if atype not in ("pri", "ds0", "data"):
            raise ValidationError(f"unknown allocation type: {atype!r}")
        try:
            slots = parse_timeslots(str(alloc.get("timeslots", "")))
        except (ValueError, TypeError):
            raise ValidationError(
                f"bad timeslot spec {alloc.get('timeslots')!r} — use forms like 1-12 or 1-4,7")
        if not slots:
            raise ValidationError(f"{atype} allocation has no timeslots")
        if min(slots) < 1 or max(slots) > 24:
            raise ValidationError("timeslots must be within 1-24 on a T1")

        if atype == "pri":
            pri_count += 1
            if pri_count > 1:
                raise ValidationError("only one PRI group per controller")
            if 24 not in slots:
                slots.append(24)
                warnings.append(
                    "PRI D-channel rides timeslot 24 — added it to the PRI group automatically")
        else:
            if alloc.get("id") is None:
                raise ValidationError(f"{atype} group needs a group number (0-23)")
            gid = int(alloc["id"])
            if not 0 <= gid <= 23:
                raise ValidationError("group numbers must be 0-23")
            if gid in ids_seen:
                raise ValidationError(
                    f"group number {gid} used twice — ds0-group and channel-group "
                    "numbers share the Serial/voice-port channel namespace")
            if pri_or_has_24(allocations) and gid == 23:
                raise ValidationError(
                    "group number 23 collides with the PRI D-channel (Serial x:23)")
            ids_seen.add(gid)
            if atype == "ds0" and alloc.get("signaling") not in DS0_SIGNALING_TYPES:
                raise ValidationError(
                    f"unknown DS0 signaling type {alloc.get('signaling')!r}")

        for s in slots:
            if s in used:
                raise ValidationError(
                    f"timeslot {s} assigned to both {used[s]} and this {atype} group")
            used[s] = atype
        alloc["slots"] = sorted(slots)
        alloc["timeslots"] = format_timeslots(slots)

    free = [s for s in range(1, 25) if s not in used]
    if free:
        warnings.append(f"timeslots left unused: {format_timeslots(free)}")
    return warnings


def pri_or_has_24(allocations):
    return any(a.get("type") == "pri" for a in allocations)


def generate_t1_commands(current, desired, global_isdn_switch_type=None):
    """Build the command list to move controller `current` (parsed model, may be
    None) to the `desired` layout. Returns (commands, warnings)."""
    warnings = validate_t1(desired)
    cid = desired["controller"]
    cmds = []

    new_pri = next((a for a in (desired.get("allocations") or [])
                    if a["type"] == "pri"), None)

    # Global ISDN switch-type must exist before pri-group is accepted.
    if new_pri:
        st = new_pri.get("switch_type") or "primary-ni"
        if st not in PRI_SWITCH_TYPES:
            raise ValidationError(f"unknown ISDN switch type {st!r}")
        if global_isdn_switch_type != st:
            cmds.append(f"isdn switch-type {st}")

    cur_pri = current.get("pri_group") if current else None
    cur_ds0 = {g["id"]: g for g in (current.get("ds0_groups") if current else [])}
    cur_ch = {g["id"]: g for g in (current.get("channel_groups") if current else [])}

    new_ds0 = {int(a["id"]): a for a in desired.get("allocations", []) if a["type"] == "ds0"}
    new_ch = {int(a["id"]): a for a in desired.get("allocations", []) if a["type"] == "data"}

    ds0_remove = []
    for gid, g in sorted(cur_ds0.items()):
        keep = (gid in new_ds0
                and new_ds0[gid]["timeslots"] == format_timeslots(g["slots"])
                and new_ds0[gid].get("signaling") == g["signaling"])
        if not keep:
            ds0_remove.append(gid)
    ch_remove = []
    for gid, g in sorted(cur_ch.items()):
        keep = (gid in new_ch
                and new_ch[gid]["timeslots"] == format_timeslots(g["slots"])
                and int(new_ch[gid].get("speed", 64)) == g["speed"])
        if not keep:
            ch_remove.append(gid)
    pri_changed = bool(cur_pri) != bool(new_pri) or (
        cur_pri and new_pri
        and format_timeslots(cur_pri["slots"]) != new_pri["timeslots"])

    # IOS refuses to delete or resize a pri-group/ds0-group while its voice
    # interface is up ("%Voice interface must be shutdown ..."), so shut the
    # affected ports/interfaces down before touching the controller.
    for gid in ds0_remove:
        cmds += [f"voice-port {cid}:{gid}", " shutdown", "exit"]
    if cur_pri and pri_changed:
        cmds += [f"voice-port {cid}:23", " shutdown", "exit",
                 f"interface {_serial_iface(cid, 23)}", " shutdown", "exit"]
    for gid in ch_remove:
        cmds += [f"interface {_serial_iface(cid, gid)}", " shutdown", "exit"]

    cmds.append(f"controller T1 {cid}")

    # --- removals first (frees the timeslots) ---
    for gid in ds0_remove:
        cmds.append(f" no ds0-group {gid}")
    for gid in ch_remove:
        cmds.append(f" no channel-group {gid}")
    if cur_pri and pri_changed:
        cmds.append(" no pri-group")

    # --- line settings ---
    for key, word in (("framing", "framing"), ("linecode", "linecode")):
        val = desired.get(key)
        if val and (not current or current.get(key) != val):
            cmds.append(f" {word} {val}")
    if desired.get("clock_source") and (
            not current or current.get("clock_source") != desired["clock_source"]):
        cmds.append(f" clock source {desired['clock_source']}")
    if desired.get("cablelength") and (
            not current or current.get("cablelength") != desired["cablelength"]):
        cmds.append(f" cablelength {desired['cablelength']}")

    # --- additions ---
    if new_pri and pri_changed:
        cmds.append(f" pri-group timeslots {new_pri['timeslots']}")
    for gid, a in sorted(new_ds0.items()):
        g = cur_ds0.get(gid)
        if not (g and format_timeslots(g["slots"]) == a["timeslots"]
                and g["signaling"] == a.get("signaling")):
            cmds.append(f" ds0-group {gid} timeslots {a['timeslots']} type {a['signaling']}")
    for gid, a in sorted(new_ch.items()):
        g = cur_ch.get(gid)
        if not (g and format_timeslots(g["slots"]) == a["timeslots"]
                and g["speed"] == int(a.get("speed", 64))):
            cmds.append(f" channel-group {gid} timeslots {a['timeslots']} speed {a.get('speed', 64)}")

    cmds.append(" no shutdown")
    cmds.append("exit")

    # --- interfaces created by the groups ---
    if new_pri:
        d = _serial_iface(cid, 23)
        cmds.append(f"interface {d}")
        ip = new_pri.get("ip") or {}
        if ip.get("address"):
            cmds.append(f" ip address {ip['address']} {ip.get('mask', '255.255.255.0')}")
        else:
            cmds.append(" no ip address")
        st = new_pri.get("switch_type") or "primary-ni"
        cmds.append(f" isdn switch-type {st}")
        if new_pri.get("incoming_voice", True):
            cmds.append(" isdn incoming-voice voice")
        pe = new_pri.get("protocol_emulate")
        if pe in ("network", "user"):
            cmds.append(f" isdn protocol-emulate {pe}")
        if new_pri.get("trunk_group") not in (None, ""):
            cmds.append(f" trunk-group {new_pri['trunk_group']}")
        cmds.append(" no shutdown")
        cmds.append("exit")
        cmds += [f"voice-port {cid}:23", " no shutdown", "exit"]

    for gid in sorted(new_ds0):
        cmds += [f"voice-port {cid}:{gid}", " no shutdown", "exit"]

    for gid, a in sorted(new_ch.items()):
        iface = _serial_iface(cid, gid)
        cmds.append(f"interface {iface}")
        if a.get("description"):
            cmds.append(f" description {a['description']}")
        enc = a.get("encapsulation", "ppp")
        if enc in ("ppp", "hdlc", "frame-relay"):
            cmds.append(f" encapsulation {enc}")
        ip = a.get("ip") or {}
        if a.get("ip_unnumbered"):
            cmds.append(f" ip unnumbered {a['ip_unnumbered']}")
        elif ip.get("address"):
            cmds.append(f" ip address {ip['address']} {ip.get('mask', '255.255.255.0')}")
        cmds.append(" no shutdown")
        cmds.append("exit")

    return cmds, warnings


# ---------------- ethernet / subinterfaces ----------------

def generate_ethernet_commands(op):
    """One ethernet operation -> IOS commands.

    op["action"]:
      subif_create: parent, vlan, unit?, ip, mask, description?, native?
      subif_delete: name
      iface_update: name + any of ip/mask, clear_ip, description, shutdown
    """
    import re as _re
    ifname = _re.compile(r"^[A-Za-z-]+\d+(/\d+)*(\.\d+)?$")
    action = op.get("action")

    if action == "subif_create":
        parent = op.get("parent", "")
        if not ifname.match(parent) or "." in parent:
            raise ValidationError(f"bad parent interface {parent!r}")
        vlan = int(op.get("vlan", 0))
        if not 1 <= vlan <= 4094:
            raise ValidationError("VLAN must be 1-4094")
        unit = int(op.get("unit") or vlan)
        cmds = [f"interface {parent}.{unit}"]
        if op.get("description"):
            cmds.append(f" description {op['description']}")
        native = " native" if op.get("native") else ""
        cmds.append(f" encapsulation dot1Q {vlan}{native}")
        ip = str(op.get("ip") or "").strip().lower()
        if ip == "dhcp":
            cmds.append(" ip address dhcp")
        elif ip:
            cmds.append(f" ip address {op['ip']} {op.get('mask', '255.255.255.0')}")
        cmds += [" no shutdown", "exit"]
        return cmds

    if action == "subif_delete":
        name = op.get("name", "")
        if not ifname.match(name) or "." not in name:
            raise ValidationError(f"not a subinterface: {name!r}")
        return [f"no interface {name}"]

    if action == "iface_update":
        name = op.get("name", "")
        if not ifname.match(name):
            raise ValidationError(f"bad interface name {name!r}")
        cmds = [f"interface {name}"]
        if "description" in op:
            d = (op["description"] or "").strip()
            cmds.append(f" description {d}" if d else " no description")
        if op.get("clear_ip"):
            cmds.append(" no ip address")
        elif str(op.get("ip") or "").strip().lower() == "dhcp":
            cmds.append(" ip address dhcp")
        elif op.get("ip"):
            cmds.append(f" ip address {op['ip']} {op.get('mask', '255.255.255.0')}")
        if "shutdown" in op:
            cmds.append(" shutdown" if op["shutdown"] else " no shutdown")
        cmds.append("exit")
        if len(cmds) <= 2:
            raise ValidationError("no changes requested")
        return cmds

    raise ValidationError(f"unknown ethernet action {action!r}")


# ---------------- OSPF ----------------

import re as _re

_IP_RE = _re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def _valid_ip(s):
    m = _IP_RE.match(s or "")
    return bool(m) and all(0 <= int(o) <= 255 for o in m.groups())


def _valid_area(a):
    a = str(a)
    return a.isdigit() and 0 <= int(a) <= 4294967295 or _valid_ip(a)


def generate_ospf_commands(current, desired):
    """Diff a desired OSPF process description against the parsed current one.

    desired: {
      process_id, delete?, router_id?, networks: [{network, wildcard, area}],
      passive_default?, passive_interfaces?, no_passive_interfaces?,
      redistribute_connected?: {enabled, subnets},
      redistribute_static?:    {enabled, subnets},
      default_information?:    {enabled, always},
    }
    Returns (commands, warnings).
    """
    warnings = []
    try:
        pid = int(desired.get("process_id"))
    except (TypeError, ValueError):
        raise ValidationError("OSPF process id must be a number")
    if not 1 <= pid <= 65535:
        raise ValidationError("OSPF process id must be 1-65535")

    if desired.get("delete"):
        return [f"no router ospf {pid}"], warnings

    cur = current or {
        "router_id": None, "networks": [], "passive_default": False,
        "passive_interfaces": [], "no_passive_interfaces": [],
        "redistribute": [], "default_information": None,
    }
    cmds = [f"router ospf {pid}"]

    # router-id
    rid = (desired.get("router_id") or "").strip()
    if rid:
        if not _valid_ip(rid):
            raise ValidationError(f"router-id {rid!r} is not an IPv4 address")
        if cur.get("router_id") != rid:
            cmds.append(f" router-id {rid}")
            if cur.get("router_id"):
                warnings.append("router-id change takes effect after "
                                "'clear ip ospf process' (run it in the Console)")
    elif cur.get("router_id"):
        cmds.append(" no router-id")

    # networks
    des_nets = []
    for n in desired.get("networks", []):
        net, wc, area = (n.get("network", "").strip(),
                         n.get("wildcard", "").strip(), str(n.get("area", "")).strip())
        if not _valid_ip(net):
            raise ValidationError(f"bad network address {net!r}")
        if not _valid_ip(wc):
            raise ValidationError(f"bad wildcard mask {wc!r} (e.g. 0.0.0.255)")
        if not _valid_area(area):
            raise ValidationError(f"bad area {area!r}")
        des_nets.append((net, wc, area))
    cur_nets = [(n["network"], n["wildcard"], str(n["area"]))
                for n in cur.get("networks", [])]
    for net, wc, area in cur_nets:
        if (net, wc, area) not in des_nets:
            cmds.append(f" no network {net} {wc} area {area}")
    for net, wc, area in des_nets:
        if (net, wc, area) not in cur_nets:
            cmds.append(f" network {net} {wc} area {area}")

    # passive interfaces
    want_default = bool(desired.get("passive_default"))
    if want_default != cur.get("passive_default", False):
        cmds.append(" passive-interface default" if want_default
                    else " no passive-interface default")
    if want_default:
        want_active = set(desired.get("no_passive_interfaces") or [])
        cur_active = set(cur.get("no_passive_interfaces") or [])
        for i in sorted(cur_active - want_active):
            cmds.append(f" passive-interface {i}")
        for i in sorted(want_active - cur_active):
            cmds.append(f" no passive-interface {i}")
    else:
        want_passive = set(desired.get("passive_interfaces") or [])
        cur_passive = set(cur.get("passive_interfaces") or [])
        for i in sorted(cur_passive - want_passive):
            cmds.append(f" no passive-interface {i}")
        for i in sorted(want_passive - cur_passive):
            cmds.append(f" passive-interface {i}")

    # redistribute connected/static (other redistribute lines are left alone)
    cur_redist = {r.split()[0]: r for r in cur.get("redistribute", [])}
    for src in ("connected", "static"):
        want = desired.get(f"redistribute_{src}") or {}
        line = src + (" subnets" if want.get("subnets", True) else "")
        if want.get("enabled"):
            if cur_redist.get(src) != line:
                cmds.append(f" redistribute {line}")
        elif src in cur_redist:
            cmds.append(f" no redistribute {src}")
    untouched = [r for r in cur.get("redistribute", [])
                 if r.split()[0] not in ("connected", "static")]
    if untouched:
        warnings.append("left other redistribute lines untouched: "
                        + "; ".join(untouched))

    # default-information originate
    di = desired.get("default_information") or {}
    want_line = ("originate" + (" always" if di.get("always") else "")) \
        if di.get("enabled") else None
    cur_di = cur.get("default_information")
    cur_line = None if cur_di is None else \
        ("originate" + ((" " + cur_di) if cur_di else ""))
    if want_line and want_line != cur_line:
        cmds.append(f" default-information {want_line}")
    elif not want_line and cur_line is not None:
        cmds.append(" no default-information originate")

    cmds.append("exit")
    if len(cmds) == 2 and current is not None:
        warnings.append("no changes — desired state matches the router")
    return cmds, warnings


# ---------------- voice-port PLAR ----------------

def generate_plar_commands(port, number=None, opx=False, clear=False,
                           description=None):
    """Voice-port settings: `connection plar` (auto-ringdown: lifting the
    handset immediately dials `number`) and/or the port description.
    description=None leaves it alone; "" removes it."""
    import re as _re
    if not _re.match(r"^[\d/:.]+$", port or ""):
        raise ValidationError(f"bad voice port {port!r}")
    cmds = [f"voice-port {port}"]
    if description is not None:
        d = _re.sub(r"[\r\n?]", " ", str(description)).strip()
        cmds.append(f" description {d}" if d else " no description")
    if clear:
        cmds.append(" no connection plar")
    elif number is not None and str(number).strip():
        number = str(number).strip()
        if not _re.match(r"^[\d*#]{1,16}$", number):
            raise ValidationError(f"bad PLAR number {number!r}")
        cmds.append(f" connection plar{' opx' if opx else ''} {number}")
    if len(cmds) == 1:
        raise ValidationError("nothing to change on the voice port")
    # bounce the port so the change takes effect on the next off-hook
    cmds += [" shutdown", " no shutdown", "exit"]
    return cmds


# ---------------- dial peers ----------------

def generate_dial_peer_commands(peer, delete=False):
    """peer: {tag, kind, description?, destination_pattern?, port?,
    session_target?, incoming_called_number?, direct_inward_dial?,
    forward_digits?, prefix?, codec?, dtmf_relay?, shutdown?}"""
    tag = int(peer["tag"])
    if delete:
        return [f"no dial-peer voice {tag}"]

    kind = peer.get("kind", "pots")
    if kind not in ("pots", "voip"):
        raise ValidationError("dial peer kind must be pots or voip")
    cmds = [f"dial-peer voice {tag} {kind}"]

    def set_or_clear(field, keyword, present_only=False):
        val = peer.get(field)
        if val not in (None, "", False):
            cmds.append(f" {keyword} {val}" if not present_only else f" {keyword}")
        elif peer.get("_clear", {}).get(field):
            cmds.append(f" no {keyword}")

    set_or_clear("description", "description")
    set_or_clear("destination_pattern", "destination-pattern")
    set_or_clear("incoming_called_number", "incoming called-number")
    if kind == "pots":
        set_or_clear("port", "port")
        set_or_clear("forward_digits", "forward-digits")
        set_or_clear("prefix", "prefix")
        au, ap = peer.get("auth_username"), peer.get("auth_password")
        if au and ap:
            import re as _re
            if not _re.match(r"^[\w.@-]+$", str(au)):
                raise ValidationError("bad auth username")
            cmds.append(f" authentication username {au} password {ap}")
        elif peer.get("_clear", {}).get("auth_username"):
            prev = peer.get("prev_auth_username") or ""
            cmds.append(f" no authentication username {prev}".rstrip())
        if peer.get("direct_inward_dial"):
            cmds.append(" direct-inward-dial")
        elif peer.get("_clear", {}).get("direct_inward_dial"):
            cmds.append(" no direct-inward-dial")
    else:
        # protocol must precede target: "session target sip-server" is only
        # accepted once the peer is already sipv2
        set_or_clear("session_protocol", "session protocol")
        set_or_clear("session_target", "session target")
        set_or_clear("codec", "codec")
        set_or_clear("dtmf_relay", "dtmf-relay")
        if peer.get("vad") is False:
            cmds.append(" no vad")
        elif peer.get("vad") is True:
            cmds.append(" vad")
    # options common to both kinds
    if peer.get("preference") not in (None, ""):
        pref = int(peer["preference"])
        if not 0 <= pref <= 10:
            raise ValidationError("preference must be 0-10")
        cmds.append(f" preference {pref}")
    set_or_clear("translation_profile_out", "translation-profile outgoing")
    set_or_clear("translation_profile_in", "translation-profile incoming")
    if peer.get("huntstop"):
        cmds.append(" huntstop")
    elif peer.get("_clear", {}).get("huntstop"):
        cmds.append(" no huntstop")
    # free-form escape hatch: any dial-peer subcommands the form lacks
    for line in peer.get("extra_lines") or []:
        line = str(line).strip()
        if not line:
            continue
        first = line.split()[0].lower()
        if first in ("exit", "end", "dial-peer", "!") or "\r" in line or "\n" in line:
            raise ValidationError(
                f"extra line {line!r} not allowed — dial-peer subcommands only")
        cmds.append(f" {line}")
    if peer.get("shutdown"):
        cmds.append(" shutdown")
    else:
        cmds.append(" no shutdown")
    cmds.append("exit")
    return cmds
