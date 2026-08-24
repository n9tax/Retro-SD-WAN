"""IP phone provisioning (CME-SIP) and live extension status.

Both target phone families (Cisco SPA5xx, Polycom VVX) are SIP, so they
register to the router's CME SIP registrar via `voice register` config.
Phone-side bootstrap files (SPA flat-profile XML, Polycom UCS cfg) are
generated here, pushed into router flash over HTTP, and served to the
phones by the router's own TFTP server (DHCP options 150/66).
"""
import re

from .generate import ValidationError

MAC_RE = re.compile(r"^([0-9A-Fa-f]{4})\.([0-9A-Fa-f]{4})\.([0-9A-Fa-f]{4})$")


def norm_mac(mac):
    """Accept aa:bb:cc:dd:ee:ff / aabb.ccdd.eeff / bare hex; return dotted."""
    hexonly = re.sub(r"[^0-9A-Fa-f]", "", mac or "")
    if len(hexonly) != 12:
        raise ValidationError(f"bad MAC address {mac!r}")
    h = hexonly.upper()
    return f"{h[0:4]}.{h[4:8]}.{h[8:12]}"


def mac_flat(mac):
    return re.sub(r"[^0-9A-Fa-f]", "", mac).lower()


# ---------------- CME global setup ----------------

def generate_cme_setup(source_ip, max_pool=42, max_dn=100, dhcp_pool="LAN"):
    """Commands to turn on the CME SIP registrar and phone provisioning."""
    return [
        "voice service voip",
        " sip",
        "  registrar server expires max 3600 min 60",
        " exit",
        "exit",
        "voice register global",
        f" mode cme",
        f" source-address {source_ip} port 5060",
        f" max-dn {max_dn}",
        f" max-pool {max_pool}",
        " no authenticate register",
        " timeouts interdigit 8",
        "exit",
        f"ip dhcp pool {dhcp_pool}",
        # NO option 150 here on purpose: its presence makes SPA5xx phones
        # auto-detect "CME" and flip to SPCP/skinny mode, which CME 7.1
        # rejects (StationSPCPRegisterTokenReject). SIP phones use 66/160.
        f" no option 150",
        f" option 66 ip {source_ip}",
        # Polycom UC software checks custom option 160 (ASCII URL) first
        f" option 160 ascii tftp://{source_ip}",
        "exit",
    ]


# ---------------- per-phone provisioning ----------------

def next_free(ids, start=1):
    used = set(ids)
    i = start
    while i in used:
        i += 1
    return i


def generate_sip_phone(parsed, phone, delete=False):
    """phone: {mac, number, label?, pool_id?, dn_id?}
    Creates/updates a voice register dn + pool pair keyed by MAC."""
    pools = parsed.get("voice_register_pools", [])
    dns = parsed.get("voice_register_dns", [])

    if delete:
        pool = next((p for p in pools
                     if p.get("mac") and phone.get("mac")
                     and mac_flat(p["mac"]) == mac_flat(phone["mac"])), None)
        if pool is None and phone.get("pool_id") is not None:
            pool = next((p for p in pools if p["id"] == int(phone["pool_id"])), None)
        if pool is None:
            raise ValidationError("no registered pool matches that phone")
        cmds = [f"no voice register pool {pool['id']}"]
        for dn_id in pool.get("dns", {}).values():
            cmds.append(f"no voice register dn {dn_id}")
        cmds.append("voice register global")
        cmds.append(" create profile")
        cmds.append("exit")
        return cmds

    mac = norm_mac(phone.get("mac", ""))
    number = str(phone.get("number", "")).strip()
    if not re.match(r"^\d{1,16}$", number):
        raise ValidationError(f"bad extension number {number!r}")
    label = (phone.get("label") or "").strip()

    existing = next((p for p in pools
                     if p.get("mac") and mac_flat(p["mac"]) == mac_flat(mac)), None)
    if existing:
        pool_id = existing["id"]
        dn_id = existing["dns"].get(1) or next_free([d["id"] for d in dns])
    else:
        pool_id = next_free([p["id"] for p in pools])
        dn_id = next_free([d["id"] for d in dns])

    cmds = [
        f"voice register dn {dn_id}",
        f" number {number}",
        " no-reg",   # never announce local extensions to an ITSP registrar
    ]
    if label:
        cmds.append(f" name {label}")
    cmds += [
        "exit",
        f"voice register pool {pool_id}",
        f" id mac {mac}",
        f" number 1 dn {dn_id}",
        " dtmf-relay rtp-nte",
        " codec g711ulaw",
    ]
    cmds += [
        "exit",
        "voice register global",
        " create profile",
        "exit",
    ]
    return cmds


# ---------------- SCCP (skinny) phones — SPA5xx in SPCP mode, 79xx ----------------

def generate_sccp_setup(source_ip, max_ephones=24, max_dn=48):
    """Enable CME telephony-service so SCCP phones can register."""
    return [
        "telephony-service",
        f" max-ephones {max_ephones}",
        f" max-dn {max_dn}",
        f" ip source-address {source_ip} port 2000",
        " create cnf-files",
        "exit",
    ]


def generate_sccp_phone(parsed, phone, delete=False):
    """phone: {mac, number, label?, ephone_id?} -> ephone-dn + ephone pair."""
    ephones = parsed.get("ephones", [])
    dns = parsed.get("ephone_dns", [])

    if delete:
        eph = next((e for e in ephones
                    if e.get("mac") and phone.get("mac")
                    and mac_flat(e["mac"]) == mac_flat(phone["mac"])), None)
        if eph is None and phone.get("ephone_id") is not None:
            eph = next((e for e in ephones
                        if e["id"] == int(phone["ephone_id"])), None)
        if eph is None:
            raise ValidationError("no ephone matches that phone")
        cmds = [f"no ephone {eph['id']}"]
        for m in re.finditer(r"\d+:(\d+)", eph.get("buttons") or ""):
            cmds.append(f"no ephone-dn {m.group(1)}")
        cmds += ["telephony-service", " create cnf-files", "exit"]
        return cmds

    mac = norm_mac(phone.get("mac", ""))
    number = str(phone.get("number", "")).strip()
    if not re.match(r"^\d{1,16}$", number):
        raise ValidationError(f"bad extension number {number!r}")
    label = (phone.get("label") or "").strip()

    existing = next((e for e in ephones
                     if e.get("mac") and mac_flat(e["mac"]) == mac_flat(mac)), None)
    if existing:
        eph_id = existing["id"]
        m = re.search(r"1:(\d+)", existing.get("buttons") or "")
        dn_id = int(m.group(1)) if m else next_free([d["id"] for d in dns])
    else:
        eph_id = next_free([e["id"] for e in ephones])
        dn_id = next_free([d["id"] for d in dns])

    cmds = [f"ephone-dn {dn_id}", f" number {number}"]
    if label:
        cmds.append(f" name {label}")
    cmds += [
        "exit",
        f"ephone {eph_id}",
        f" mac-address {mac}",
    ]
    phone_type = (phone.get("phone_type") or "").strip()
    if phone_type:
        cmds.append(f" type {phone_type}")
    cmds += [
        f" button 1:{dn_id}",
        "exit",
        "telephony-service",
        " create cnf-files",
        "exit",
    ]
    return cmds


# ---------------- phone bootstrap files ----------------

def _gmt_string(offset_sec):
    sign = "+" if offset_sec >= 0 else "-"
    h, m = divmod(abs(int(offset_sec)) // 60, 60)
    return f"GMT{sign}{h:02d}:{m:02d}"


def spa_config(number, label, server_ip, gmt_offset_sec=-18000, app_url=None):
    """Cisco SPA5xx flat-profile XML (fetched as spa<mac>.cfg via TFTP).
    app_url ('host:port' of this app) enables the live XML directory
    service in the phone's Directory menu."""
    disp = label or number
    xmldir = ""
    if app_url:
        xmldir = (f"\n<XML_Directory_Service_Name>Show Directory"
                  f"</XML_Directory_Service_Name>"
                  f"\n<XML_Directory_Service_URL>http://{app_url}/api/prov/spadir.xml"
                  f"</XML_Directory_Service_URL>")
    return f"""<flat-profile>
<SPCP_Auto_Detect>No</SPCP_Auto_Detect>
<Time_Zone>{_gmt_string(gmt_offset_sec)}</Time_Zone>{xmldir}
<Line_Enable_1_>Yes</Line_Enable_1_>
<Proxy_1_>{server_ip}</Proxy_1_>
<Register_1_>Yes</Register_1_>
<Display_Name_1_>{disp}</Display_Name_1_>
<User_ID_1_>{number}</User_ID_1_>
<Auth_ID_1_>{number}</Auth_ID_1_>
<Use_Auth_ID_1_>No</Use_Auth_ID_1_>
<Short_Name_1_>{disp}</Short_Name_1_>
<Station_Name>{disp}</Station_Name>
<Primary_NTP_Server>{server_ip}</Primary_NTP_Server>
</flat-profile>
"""


def polycom_master():
    """000000000000.cfg — points every Polycom at its per-MAC reg file."""
    return """<?xml version="1.0" standalone="yes"?>
<APPLICATION APP_FILE_PATH="sip.ld"
 CONFIG_FILES="[PHONE_MAC_ADDRESS]-reg.cfg"
 MISC_FILES="" LOG_FILE_DIRECTORY="" OVERRIDES_DIRECTORY=""
 CONTACTS_DIRECTORY="" LICENSE_DIRECTORY=""/>
"""


def polycom_reg(number, label, server_ip, gmt_offset_sec=-18000):
    """<mac>-reg.cfg — minimal UCS registration parameters for a VVX.
    The line-key label shows the NUMBER; the friendly name rides displayName."""
    disp = label or number
    return f"""<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<polycomConfig xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <reg
    reg.1.address="{number}"
    reg.1.label="{number}"
    reg.1.displayName="{disp}"
    reg.1.type="private"
    reg.1.server.1.address="{server_ip}"
    reg.1.server.1.port="5060"
    reg.1.server.1.transport="UDPOnly"
    reg.1.server.1.register="1"
  />
  <voIpProt voIpProt.server.1.address="{server_ip}" voIpProt.server.1.port="5060"/>
  <tcpIpApp tcpIpApp.sntp.address="{server_ip}"
    tcpIpApp.sntp.gmtOffset="{int(gmt_offset_sec)}"/>
</polycomConfig>
"""


def _x(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def polycom_directory(entries):
    """<mac>-directory.xml — VVX local contact directory."""
    items = []
    for e in entries:
        num = str(e.get("number", "")).strip()
        if not re.match(r"^[0-9*#]{1,16}$", num):
            continue
        items.append(f"  <item><fn>{_x(e.get('first'))}</fn>"
                     f"<ln>{_x(e.get('last'))}</ln><ct>{num}</ct></item>")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            "<directory>\n <item_list>\n" + "\n".join(items) +
            "\n </item_list>\n</directory>\n")


def vendor_for_mac(mac):
    """Rough vendor guess from OUI for the two families we care about."""
    flat = mac_flat(mac)
    if flat.startswith(("0004f2", "64167f")):
        return "polycom"
    return "cisco-spa"


# Factory-default SPA phones request spa504G.cfg (capital G) or, in SPCP
# mode, SPA504G-cfg.xml. IOS tftp-server keeps ONE serving name per flash
# file and slash-prefixed aliases never match, so every spelling a phone
# might use is generated as its own flash file with a plain tftp-server line.
SPA_MODEL_FILES = ["spa504g.cfg", "spa502g.cfg", "spa508g.cfg",
                   "spa509g.cfg", "spa525g.cfg", "spa525g2.cfg",
                   "spa504G.cfg", "spa502G.cfg", "spa508G.cfg",
                   "spa509G.cfg", "spa525G.cfg", "spa525G2.cfg",
                   "spa303.cfg", "spa301.cfg",
                   "SPA504G-cfg.xml", "SPA502G-cfg.xml", "SPA508G-cfg.xml",
                   "SPA509G-cfg.xml", "SPA525G-cfg.xml", "SPA525G2-cfg.xml"]


def spa_redirect(server_ip):
    return f"""<flat-profile>
<SPCP_Auto_Detect>No</SPCP_Auto_Detect>
<Profile_Rule>tftp://{server_ip}/spa$MA.cfg</Profile_Rule>
<Resync_On_Reset>Yes</Resync_On_Reset>
<Resync_Periodic>3600</Resync_Periodic>
</flat-profile>
"""


SPA_DIR_PAGE = 30


def spa_directory_menu(entries, app_url):
    """CiscoIPPhoneMenu listing directory pages for SPA XML services."""
    entries = sorted(entries, key=lambda e: (e.get("first") or "").lower())
    items = []
    for i in range(0, len(entries), SPA_DIR_PAGE):
        page = entries[i:i + SPA_DIR_PAGE]
        first = (page[0].get("first") or page[0]["number"])[:10]
        last = (page[-1].get("first") or page[-1]["number"])[:10]
        items.append(
            f" <MenuItem><Name>{_x(first)} .. {_x(last)}</Name>"
            f"<URL>http://{app_url}/api/prov/spadir-{i // SPA_DIR_PAGE}.xml"
            f"</URL></MenuItem>")
    return ('<CiscoIPPhoneMenu><Title>Show Directory</Title>\n'
            + "\n".join(items) + "\n</CiscoIPPhoneMenu>\n")


def spa_directory_page(entries, page):
    entries = sorted(entries, key=lambda e: (e.get("first") or "").lower())
    chunk = entries[page * SPA_DIR_PAGE:(page + 1) * SPA_DIR_PAGE]
    rows = []
    for e in chunk:
        name = " ".join(x for x in (e.get("first"), e.get("last")) if x)[:32]
        rows.append(f" <DirectoryEntry><Name>{_x(name)}</Name>"
                    f"<Telephone>{e['number']}</Telephone></DirectoryEntry>")
    return ('<CiscoIPPhoneDirectory><Title>Show Directory</Title>\n'
            + "\n".join(rows) + "\n</CiscoIPPhoneDirectory>\n")


def provisioning_files(parsed, server_ip, gmt_offset_sec=-18000,
                       directory_entries=None, app_url=None):
    """All bootstrap files for currently provisioned pools.
    Returns {filename: content}."""
    files = {"000000000000.cfg": polycom_master()}
    for fn in SPA_MODEL_FILES:
        files[fn] = spa_redirect(server_ip)
    if directory_entries:
        dir_xml = polycom_directory(directory_entries)
        files["000000000000-directory.xml"] = dir_xml
        for p in parsed.get("voice_register_pools", []):
            mac = p.get("mac")
            if mac and not mac.startswith("ip:") \
                    and vendor_for_mac(mac) == "polycom":
                files[f"{mac_flat(mac)}-directory.xml"] = dir_xml
    dn_by_id = {d["id"]: d for d in parsed.get("voice_register_dns", [])}
    for p in parsed.get("voice_register_pools", []):
        mac = p.get("mac")
        if not mac or mac.startswith("ip:"):
            continue
        dn = dn_by_id.get(p.get("dns", {}).get(1))
        if not dn or not dn.get("number"):
            continue
        number = dn["number"]
        label = p.get("description") or dn.get("name") or number
        flat = mac_flat(mac)
        if vendor_for_mac(mac) == "polycom":
            files[f"{flat}-reg.cfg"] = polycom_reg(number, label, server_ip,
                                                   gmt_offset_sec)
        else:
            files[f"spa{flat}.cfg"] = spa_config(number, label, server_ip,
                                                 gmt_offset_sec, app_url)
    return files


def tftp_serve_commands(filenames, already_served):
    """One plain tftp-server line per file. A plain line answers requests
    both with and without a leading slash; aliases are never used because a
    new line for the same file silently replaces the old one on IOS."""
    cmds = []
    for fn in filenames:
        # an alias line for this file must be replaced with the plain form
        has_plain = any(s == f"flash:{fn}" for s in already_served)
        has_alias = any(s.startswith(f"flash:{fn} alias") for s in already_served)
        if not has_plain or has_alias:
            cmds.append(f"tftp-server flash:{fn}")
    return cmds


# ---------------- discovery (switch side) ----------------

def parse_cdp_phones(cdp_detail_text):
    """Pull phones out of `show cdp neighbors detail` on the switch."""
    phones = []
    for block in cdp_detail_text.split("-------------------------"):
        dev = re.search(r"Device ID:\s*(\S+)", block)
        port = re.search(r"Interface:\s*(\S+?),", block)
        platform = re.search(r"Platform:\s*(.+?),", block)
        if not dev or not port:
            continue
        name = dev.group(1)
        m = re.match(r"^SEP([0-9A-Fa-f]{12})$", name)
        caps = re.search(r"Capabilities:\s*(.+)", block)
        is_phone = caps and "Phone" in caps.group(1)
        if not (m or is_phone):
            continue
        mac = None
        if m:
            h = m.group(1).upper()
            mac = f"{h[0:4]}.{h[4:8]}.{h[8:12]}"
        phones.append({
            "device_id": name,
            "mac": mac,
            "switch_port": port.group(1),
            "platform": (platform.group(1).strip() if platform else ""),
        })
    return phones


# ---------------- live extension status ----------------

def parse_voice_port_summary(text):
    """`show voice port summary` -> {port: {status, admin, oper}}
    Example row:  0/0/0  --  fxs-ls   up   dorm  on-hook  idle  y"""
    ports = {}
    for line in text.splitlines():
        m = re.match(
            r"^\s*(\S+)\s+(\S+)\s+(\S+)\s+(up|down)\s+(\S+)\s+"
            r"(on-hook|off-hook|idle|ringing|\S+)\s+(\S+)", line)
        if m and re.match(r"^\d", m.group(1)):
            ports[m.group(1)] = {
                "admin": m.group(4), "oper": m.group(5),
                "hook": m.group(6), "call_status": m.group(7),
            }
    return ports


def parse_active_calls_brief(text):
    """`show call active voice brief` -> list of {peer_tag, origin, number}
    legs grouped by call id prefix."""
    calls = {}
    for line in text.splitlines():
        m = re.match(
            r"^(\S+)\s*:\s*\S+\s+\S+\s+\+?\S*\s+pid:(\d+)\s+"
            r"(Answer|Originate)\s+(\S*)\s+(\S+)", line)
        if m:
            cid = m.group(1)
            calls.setdefault(cid, []).append({
                "peer_tag": int(m.group(2)),
                "origin": m.group(3),
                "number": m.group(4),
                "state": m.group(5),
            })
    return calls


def parse_voice_call_summary(text):
    """`show voice call summary` -> {port: "VTSP/VPM state string"}."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([\d/:.]+)\s+(.*)$", line.rstrip())
        if m and re.match(r"^\d", m.group(1)):
            out[m.group(1)] = m.group(2).strip()
    return out


def classify_analog_state(state_str, hook):
    """Map VTSP/VPM state text + hook state to a grid state.
    NOTE: FXSLS_CONNECT just means the port is cut through to a DSP — true
    for plain dial tone — so 'connected' is NEVER decided here; only the
    active-call table can prove a real two-party call."""
    s = (state_str or "").upper()
    if "WAIT_OFFHOOK" in s or "RINGING" in s:
        return "ringing"
    if "DISCONNECT" in s or "RELEASE" in s:
        return "failed"          # tearing down while handset still up
    if hook == "off-hook":
        return "offhook"
    return "idle"


def parse_isdn_service(text):
    """`show isdn service` -> {channel: state} (0=idle 1=proposed 2=busy...).
    The Channel row prints last-digit-only numbers (…8 9 0 1 2…) so channels
    are positional, and only the State row belonging to the 'Channel State'
    table counts (a 'Service State' table with identical layout follows)."""
    in_channel_state = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Channel State"):
            in_channel_state = True
        elif s.startswith("Service State"):
            in_channel_state = False
        elif in_channel_state and s.startswith("State") and ":" in s:
            digits = re.findall(r"\d", s.split(":", 1)[1])
            return {i + 1: int(d) for i, d in enumerate(digits)}
    return {}


def busy_channels_from_call_summary(call_states, controller_id):
    """Active call legs on 'X/Y/Z:23.<ch>' rows -> set of busy B channels.
    Perfectly synchronized with the same poll, unlike `show isdn service`."""
    busy = set()
    prefix = controller_id + ":"
    for port, state in call_states.items():
        if port.startswith(prefix) and "." in port \
                and state.replace("-", "").strip():
            try:
                busy.add(int(port.rsplit(".", 1)[1]))
            except ValueError:
                pass
    return busy


def pri_slot_map(controller, isdn_states, busy_extra=None):
    """Merge controller allocations with live ISDN channel states into a
    24-slot list for the dashboard graphic."""
    slots = []
    data_slots, pri_slots = set(), set()
    for g in controller.get("channel_groups", []):
        data_slots.update(g["slots"])
    if controller.get("pri_group"):
        pri_slots.update(controller["pri_group"]["slots"])
    for n in range(1, 25):
        if n in data_slots:
            kind, busy = "data", True   # PPP channel: nailed up
        elif n == 24 and 24 in pri_slots:
            kind, busy = "dchan", True
        elif n in pri_slots:
            kind = "b"
            busy = isdn_states.get(n, 0) == 2 or n in (busy_extra or set())
        else:
            kind, busy = "unused", False
        slots.append({"n": n, "kind": kind, "busy": busy})
    return slots


def parse_sip_registrar(text):
    """`show sip-ua status registrar` -> {number: {expires, contact}}
    Columns: Line, destination, expires(sec), contact."""
    regs = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\S+)\s+(\d+)\s+(\S+)", line)
        if m:
            regs[m.group(1)] = {"expires": int(m.group(3)),
                                "contact": m.group(4)}
    return regs


def parse_ephone_status(text):
    """`show ephone` -> {number: {registered, state, mac, ip}}."""
    out = {}
    current = None
    for line in text.splitlines():
        m = re.search(r"ephone-\d+.*Mac:([0-9A-Fa-f.]+).*?"
                      r"(REGISTERED|UNREGISTERED|DECEASED)", line)
        if m:
            current = {"mac": m.group(1),
                       "registered": m.group(2) == "REGISTERED",
                       "ip": None}
            continue
        if current is None:
            continue
        m = re.match(r"\s*IP:(\S+)", line)
        if m:
            current["ip"] = m.group(1)
            continue
        m = re.match(r"\s*button \d+:\s*dn \d+\s+number (\d+).*?"
                     r"CH\d+\s+(\S+)", line)
        if m:
            out[m.group(1)] = {**current, "state": m.group(2)}
    return out


def build_extension_grid(parsed, vp_summary, active_calls, sip_regs,
                         ephone_status=None, call_states=None):
    """Merge config + live data into one extension status list."""
    exts = []

    # analog ports via their POTS dial peers
    peer_by_port = {}
    for p in parsed.get("dial_peers", []):
        if p.get("kind") == "pots" and p.get("port") and p.get("destination_pattern"):
            peer_by_port.setdefault(p["port"], p)

    # who's on a call right now, keyed by dial-peer tag and by number.
    # a number's own leg with CallOrigin "Answer" means the router answered
    # its call attempt -> that extension is the ORIGINATOR (outbound).
    inuse_by_tag = {}
    inuse_by_number = {}
    for legs in active_calls.values():
        nums = [l["number"] for l in legs if l["number"]]
        for leg in legs:
            others = [n for n in nums if n != leg["number"]] or ["?"]
            direction = "outbound" if leg["origin"] == "Answer" else "inbound"
            info = {"peer": others[0], "direction": direction}
            inuse_by_tag[leg["peer_tag"]] = info
            if leg["number"]:
                inuse_by_number[leg["number"]] = info

    call_states = call_states or {}
    for port, peer in sorted(peer_by_port.items()):
        vp = vp_summary.get(port, {})
        number = peer["destination_pattern"]
        state = classify_analog_state(call_states.get(port),
                                      vp.get("hook", ""))
        peer_num = direction = None
        info = inuse_by_tag.get(peer["tag"]) or inuse_by_number.get(number)
        if info and info["peer"] and info["peer"] != "?":
            # a real two-party call — anything one-legged is just call setup
            state = "connected"
            peer_num = info["peer"]
            direction = info["direction"]
        exts.append({
            "number": number, "kind": "analog", "where": port,
            "label": peer.get("description") or "",
            "state": state, "peer": peer_num, "direction": direction,
            "oper": vp.get("oper", "?"),
        })

    # SIP phones via voice register pools
    dn_by_id = {d["id"]: d for d in parsed.get("voice_register_dns", [])}
    for pool in parsed.get("voice_register_pools", []):
        dn = dn_by_id.get(pool.get("dns", {}).get(1))
        if not dn or not dn.get("number"):
            continue
        number = dn["number"]
        reg = sip_regs.get(number)
        state = "registered" if reg else "unregistered"
        peer_num = direction = None
        info = inuse_by_number.get(number)
        if info:
            state = "connected"
            peer_num = info["peer"]
            direction = info["direction"]
        exts.append({
            "number": number, "kind": "sip",
            "where": pool.get("mac") or f"pool {pool['id']}",
            "label": pool.get("description") or dn.get("name") or "",
            "state": state, "peer": peer_num, "direction": direction,
            "oper": reg["contact"] if reg else "not registered",
        })

    # dynamic registrations (SIP-SRST pools, remote accounts) — anything
    # in the registrar table that no pool/dn above claimed
    known = {x["number"] for x in exts}
    for number, reg in sorted(sip_regs.items()):
        if number in known or not isinstance(reg, dict):
            continue
        info = inuse_by_number.get(number)
        exts.append({
            "number": number, "kind": "sip", "where": "dynamic",
            "label": "remote",
            "state": "connected" if info else "registered",
            "peer": info["peer"] if info else None,
            "direction": info["direction"] if info else None,
            "oper": reg.get("contact") or "registered",
        })

    # SCCP phones via ephones
    ephone_status = ephone_status or {}
    dn_by_id = {d["id"]: d for d in parsed.get("ephone_dns", [])}
    for eph in parsed.get("ephones", []):
        m = re.search(r"1:(\d+)", eph.get("buttons") or "")
        dn = dn_by_id.get(int(m.group(1))) if m else None
        if not dn or not dn.get("number"):
            continue
        number = dn["number"]
        live = ephone_status.get(number, {})
        if not live.get("registered", False):
            state = "unregistered"
        else:
            ch = (live.get("state") or "IDLE").upper()
            state = {"IDLE": "registered", "RINGING": "ringing",
                     "CONNECTED": "connected", "SIEZE": "offhook",
                     "SEIZE": "offhook", "ALERTING": "ringing",
                     "HOLD": "connected"}.get(ch, "registered")
        info = inuse_by_number.get(number)
        peer_num = direction = None
        if info:
            state = "connected"
            peer_num = info["peer"]
            direction = info["direction"]
        exts.append({
            "number": number, "kind": "sccp",
            "where": eph.get("mac") or f"ephone {eph['id']}",
            "label": dn.get("name") or "",
            "state": state, "peer": peer_num, "direction": direction,
            "oper": live.get("ip") or ("registered" if live.get("registered")
                                       else "not registered"),
        })
    return exts


# ---------------- bulk number ranges ----------------

def generate_bulk_numbers(parsed, ports, start_number, label_prefix=""):
    """Assign consecutive numbers to analog voice ports.
    Updates the first existing POTS dial peer per port, or creates one."""
    if not re.match(r"^\d{1,15}$", str(start_number)):
        raise ValidationError("start number must be digits")
    ports = list(ports)
    if not ports:
        raise ValidationError("no ports selected")
    peers = parsed.get("dial_peers", [])
    peers_by_port = {}
    for p in peers:
        if p.get("kind") == "pots" and p.get("port"):
            peers_by_port.setdefault(p["port"], []).append(p)
    used_tags = {p["tag"] for p in peers}

    cmds, notes = [], []
    number = int(start_number)
    width = len(str(start_number))
    for port in ports:
        num = str(number).zfill(width)
        existing = peers_by_port.get(port, [])
        if existing:
            peer = existing[0]
            cmds += [f"dial-peer voice {peer['tag']} pots",
                     f" destination-pattern {num}",
                     " no sip-register", "exit"]
            if len(existing) > 1:
                notes.append(f"{port}: has {len(existing)} dial peers; "
                             f"updated tag {peer['tag']}, left "
                             + ", ".join(str(p['tag']) for p in existing[1:])
                             + " alone")
        else:
            tag = int(num) if int(num) not in used_tags else None
            if tag is None:
                tag = max(used_tags | {1000}) + 1
            used_tags.add(tag)
            cmds += [f"dial-peer voice {tag} pots",
                     f" destination-pattern {num}",
                     f" port {port}",
                     " no sip-register"]
            if label_prefix:
                cmds.append(f" description {label_prefix} {num}")
            cmds.append("exit")
        number += 1
    return cmds, notes


# ---------------- DSP / PVDM resources ----------------

def parse_inventory_voice(text):
    """`show inventory` -> installed PVDM modules and voice cards:
    [{name, descr, pid, sn, kind: 'dsp'|'voice'}]."""
    mods = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        m = re.search(r'NAME:\s*"([^"]*)",\s*DESCR:\s*"([^"]*)"', block)
        p = re.search(r"PID:\s*([^\s,]+)", block)
        s = re.search(r"SN:\s*(\S+)", block)
        if not (m and p):
            continue
        pid = p.group(1)
        blob = m.group(1) + " " + m.group(2) + " " + pid
        if "PVDM" in blob:
            kind = "dsp"
        elif re.search(r"\bVIC|\bVWIC|voice|FXS|FXO|Modem Card", blob, re.I):
            kind = "voice"
        else:
            continue
        mods.append({"name": m.group(1), "descr": m.group(2), "pid": pid,
                     "sn": s.group(1) if s else "", "kind": kind})
    return mods


def parse_dsp_groups(text):
    """`show voice dsp group all` -> per-slot rollup:
    [{slot, dsps, up, credits_max, credits_used, voice_ch, sig_ch}]."""
    slots, cur = [], None
    for line in text.replace("\r", "").splitlines():
        s = line.strip()
        m = re.match(r"DSP groups on slot (\d+)", s)
        if m:
            cur = {"slot": int(m.group(1)), "dsps": 0, "up": 0,
                   "credits_max": 0, "credits_used": 0,
                   "voice_ch": 0, "sig_ch": 0}
            slots.append(cur)
            continue
        if cur is None:
            continue
        if re.match(r"dsp \d+:", s):
            cur["dsps"] += 1
        elif re.match(r"State:\s*UP", s):
            cur["up"] += 1
        else:
            for key, pat in (("credits_max", r"Max credits:\s*(\d+)"),
                             ("credits_used", r"Credits used:\s*(\d+)"),
                             ("voice_ch", r"Voice channels allocated:\s*(\d+)"),
                             ("sig_ch", r"Signaling channels allocated:\s*(\d+)")):
                m = re.match(pat, s)
                if m:
                    cur[key] += int(m.group(1))
    return slots


def generate_remote_sip_account(parsed, acct):
    """SIP account for a softphone/ATA/phone on any routed subnet: a
    voice register pool identified by source network instead of MAC,
    carrying username/password. NOTE: CME only challenges REGISTER when
    'authenticate register' is on (left off so the MAC-provisioned phones
    keep working) — the credentials still matter: clients insist on them
    and the username documents who the account belongs to."""
    number = str(acct.get("number", "")).strip()
    if not re.match(r"^\d{1,16}$", number):
        raise ValidationError(f"bad extension number {number!r}")
    username = (acct.get("username") or number).strip()
    if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", username):
        raise ValidationError("username: letters/digits/._- only")
    password = (acct.get("password") or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]{4,64}$", password):
        raise ValidationError("password: 4-64 chars, letters/digits/._-")
    label = (acct.get("label") or "").strip()
    subnet = (acct.get("subnet") or "").strip().replace("/", " ")
    if subnet.lower() in ("", "any", "anywhere", "all"):
        subnet = "0.0.0.0 0.0.0.0"
    if not re.match(r"^\d+\.\d+\.\d+\.\d+ \d+\.\d+\.\d+\.\d+$", subnet):
        raise ValidationError(
            "subnet must be 'network mask', e.g. 10.1.2.0 255.255.255.0 "
            "(default 0.0.0.0 0.0.0.0 = register from anywhere)")
    net, mask = subnet.split()

    pools = parsed.get("voice_register_pools", [])
    dns = parsed.get("voice_register_dns", [])
    pool_id = next_free([p["id"] for p in pools])
    dn_id = next_free([d["id"] for d in dns])

    cmds = ["voice service voip", " sip",
            "  registrar server expires max 3600 min 60",
            " exit", "exit"]
    g = parsed.get("voice_register_global") or {}
    if g.get("mode") == "cme":
        # CME mode: pool bound to a dn; only CME accepts id network on
        # some versions — errors now surface if this one refuses
        cmds += [f"voice register dn {dn_id}",
                 f" number {number}",
                 " no-reg"]
        if label:
            cmds.append(f" name {label}")
        cmds += ["exit",
                 f"voice register pool {pool_id}",
                 f" id network {net} mask {mask}",
                 f" number 1 dn {dn_id}",
                 f" username {username} password {password}",
                 " dtmf-relay rtp-nte",
                 " codec g711ulaw",
                 "exit",
                 "voice register global",
                 " create profile",
                 "exit"]
    else:
        # SIP-SRST style (no mode cme): the pool admits registrations from
        # the network and the number binds dynamically at REGISTER time —
        # newer CME rejects id network in cme mode ("only accept mac"),
        # this shape works there. Credentials are for the client's benefit.
        cmds += [f"voice register pool {pool_id}",
                 f" id network {net} mask {mask}",
                 " dtmf-relay rtp-nte",
                 " codec g711ulaw",
                 "exit"]
    return cmds
