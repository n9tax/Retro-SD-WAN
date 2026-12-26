"""Every setting of a Total Control chassis, readable and changeable.

Two sources, one shape. The DSP cards and the NMC are set over SNMP, and what
there is to set comes from tc_settings.json (built by tools/make_tc_settings.py
from 3Com's own manager). The HiPer ARC is set on its command line; ARC_PAGES
below pairs each `set` command with the line of `show` that carries its value.

A page is read as {"groups": [{"name", "settings": [{"id", "name", "type",
"value", ...}]}]} and changed with {id: new value}."""
import json
import os
import re
import time

from router import totalcontrol as tc
from router.generate import ValidationError

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tc_settings.json")) as _f:
    CATALOG = json.load(_f)

RESTART = {                              # only read when the card starts
    f"{tc.E}.27.1.1.10", f"{tc.E}.27.1.1.11", "1.3.6.1.2.1.10.18.6.1.11"}
CUTS_OFF = re.compile(r"LAN IP Address|LAN Subnet Mask|Default Gateway IP|LAN Interface")
# belongs to one T1, or tests it: never part of "same as the other card"
NOT_COPIED = {"1.3.6.1.2.1.10.18.6.1.8", "1.3.6.1.2.1.10.18.6.1.7", "1.3.6.1.2.1.10.18.6.1.9"}
SECTIONS = {"PS": "", "FL": "Alarms: ", "PF": "Readings: "}
SKIP = {"IP Group", "ICMP Group", "TCP Group", "UDP Group", "Bulk Access"}
MAX_VARBINDS = 10


# ---------- what is in the chassis ----------

def parts(nmc):
    """{"slots": [13, ..], "modems": {13: 24}} from the entity table."""
    slots, modems = set(), {}
    base = f"{tc.E}.1.6.3."
    for idx, v in nmc.walk(tc.OID["ent_type"]).items():
        ei, tail = tc._num(idx), str(v).lstrip(".")
        kind = tc.M.KNOWN_ENTITIES.get(tc._num(tail[len(base):]) if tail.startswith(base) else None, "")
        if ei and "DS1" in kind:
            slots.add(ei // 1000)
        elif ei and "Modem" in kind and ei % 1000:
            modems[ei // 1000] = modems.get(ei // 1000, 0) + 1
    return {"slots": sorted(slots), "modems": modems}


def instances(page, have):
    """[(id, label)] of one hardware page."""
    if page == "t1":
        return [(f"{s * 1000 + 25}", f"slot {s}") for s in have["slots"]]
    if page == "card":
        return [(f"{s * 1000}", f"slot {s}") for s in have["slots"]]
    if page == "template":
        return [(f"{s * 1000}.{t}", f"slot {s} template {t}") for s in have["slots"] for t in (1, 2, 3, 4)]
    if page == "modem":
        return [(f"{s * 1000 + m}", f"slot {s} modem {m}")
                for s in have["slots"] for m in range(1, have["modems"].get(s, 0) + 1)]
    if page == "nmc":
        return [("nmc", "management card")]
    raise ValidationError(f"unknown settings page {page!r}")


def _check_instance(page, inst):
    ok = {"t1": r"\d{1,2}025", "card": r"\d{1,2}000", "template": r"\d{1,2}000\.[1-4]",
          "modem": r"\d{1,2}0[0-3]\d", "nmc": r"nmc"}.get(page)
    if not ok or not re.fullmatch(ok, str(inst)):
        raise ValidationError(f"no such part: {page} {inst}")


# ---------- hardware pages (SNMP) ----------

def _oid(s, page, inst):
    """Full OID of a setting on one part. "index" is how 3Com's file says it
    is numbered: 1 the entity, 4 entity.template, 5 the slot, 0 nothing."""
    if s["index"] in ("0", ""):
        return s["oid"]
    if s["index"] == "5":
        return f"{s['oid']}.{17 if page == 'nmc' else int(inst.split('.')[0]) // 1000}"
    return f"{s['oid']}.{17000 if page == 'nmc' else inst}"


def _get(nmc, oids):
    """Like nmc.get in chunks. SNMPv1 refuses a whole request over one
    missing object, so a refused one is halved until it is found."""
    out = {}
    for i in range(0, len(oids), MAX_VARBINDS):
        part = oids[i:i + MAX_VARBINDS]
        got = nmc.get(part)
        if len(part) > 1 and all(v is None for v in got.values()):
            h = len(part) // 2
            got = {**_get(nmc, part[:h]), **_get(nmc, part[h:])}
        out.update(got)
    return out


def _groups(page, tables=False):
    """Settings first, then the alarms, then what can only be read."""
    for g in sorted(CATALOG[page]["groups"], key=lambda g: list(SECTIONS).index(g["section"])):
        if g["name"] in SKIP:
            continue
        if bool(g.get("table")) == tables:
            yield g


def read(nmc, page, inst):
    _check_instance(page, inst)
    want = {_oid(s, page, inst) for g in _groups(page) for s in g["settings"]}
    got = _get(nmc, sorted(want))
    groups = []
    for g in _groups(page):
        rows = []
        for s in g["settings"]:
            oid = _oid(s, page, inst)
            if got.get(oid) is None:
                continue                          # this card's code doesn't have it
            row = {"id": s["oid"], "name": s["name"], "type": s["type"], "value": got[oid]}
            row.update({k: s[k] for k in ("choices", "min", "max", "default", "ro") if k in s})
            if s["oid"] in RESTART:
                row["restart"] = True
            if s["oid"] in NOT_COPIED:
                row["own"] = True
            if CUTS_OFF.search(s["name"]):
                row["careful"] = "a wrong value here cuts this app off from the management card"
            rows.append(row)
        if rows:
            groups.append({"name": SECTIONS[g["section"]] + g["name"], "settings": rows})
    out = {"groups": groups}
    if page in ("t1", "card"):                    # slow to read, so only when opened
        out["tables"] = [{"name": g["name"]} for g in _groups(page, tables=True) if "Interval" not in g["name"]]
    return out


def read_table(nmc, page, inst, name):
    """A per-timeslot or call routing table: rows of settings."""
    _check_instance(page, inst)
    g = next((g for g in _groups(page, tables=True) if g["name"] == name), None)
    if not g:
        raise ValidationError(f"unknown table {name!r}")
    cols = g["settings"]
    n = 24 if page == "t1" else len(nmc.walk(f"{cols[0]['oid']}.{inst}"))
    got = _get(nmc, [f"{c['oid']}.{inst}.{i}" for i in range(1, n + 1) for c in cols])
    return {"name": name, "columns": [{**c, "id": c["oid"]} for c in cols],
            "rows": [[got.get(f"{c['oid']}.{inst}.{i}") for c in cols] for i in range(1, n + 1)]}


def check(s, v):
    """A typed-in value as the card wants it, or ValidationError."""
    name = s["name"]
    if s.get("ro"):
        raise ValidationError(f"{name} can't be changed")
    if s["type"] in ("enum", "int"):
        v = tc._num(v)
        if s["type"] == "enum":
            if v not in [c[0] for c in s["choices"]]:
                raise ValidationError(f"{name}: not one of its choices")
        elif v is None or not s.get("min", -2**31) <= v <= s.get("max", 2**31 - 1):
            raise ValidationError(f"{name} must be a number from {s.get('min')} to {s.get('max')}")
        return "i", v
    v = str(v if v is not None else "")
    if s["type"] == "ip":
        m = re.fullmatch(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})", v.strip())
        if not m or any(int(x) > 255 for x in m.groups()):
            raise ValidationError(f"{name} must be an IPv4 address")
        return "a", v.strip()
    if s["type"] != "text":
        raise ValidationError(f"{name} can't be changed here")
    if len(v) > s.get("max", 255) or not v.isprintable() or not v.isascii():
        raise ValidationError(f"{name}: at most {s.get('max', 255)} plain characters")
    return "s", v


def write(nmc, page, insts, changes):
    """changes: {setting id: value}, or "id/row" for a table. Every part in
    `insts` gets them all. Each is read back: a card may say yes and keep its
    old value. -> [{"inst", "name", "ok", "error", "value"}]"""
    flat = {s["oid"]: s for t in (False, True) for g in _groups(page, t) for s in g["settings"]}
    todo = []
    for key, v in changes.items():
        sid, _, row = str(key).partition("/")
        if sid not in flat or (row and not re.fullmatch(r"\d{1,3}", row)):
            raise ValidationError(f"unknown setting {key}")
        todo.append((flat[sid], row, *check(flat[sid], v)))
    if not todo:
        raise ValidationError("nothing to change")
    for inst in insts:
        _check_instance(page, inst)
    out = []
    for inst in insts:
        items = [(s, _oid(s, page, inst) + (f".{row}" if row else ""), t, v, row) for s, row, t, v in todo]
        errors = {}
        for i in range(0, len(items), MAX_VARBINDS):
            _set(nmc, items[i:i + MAX_VARBINDS], errors)
        now = _get(nmc, [x[1] for x in items])
        for s, oid, t, v, row in items:
            err = errors.get(oid)
            if not err and str(now.get(oid)) != str(v):
                time.sleep(0.5)
                now[oid] = nmc.get([oid])[oid]
                if str(now[oid]) != str(v):
                    err = "the card accepted it but kept its old value"
            out.append({"inst": inst, "id": s["oid"] + (f"/{row}" if row else ""), "ok": not err, "error": err,
                        "name": s["name"] + (f" ({row})" if row else ""), "value": now.get(oid),
                        "restart": s["oid"] in RESTART})
    return out


def _set(nmc, items, errors):
    """One request for all; if refused, one by one to find out which."""
    try:
        nmc.set([(oid, t, v) for _, oid, t, v, _ in items])
    except tc.TcError as e:
        if "refused" not in str(e):
            raise
        if len(items) == 1:
            errors[items[0][1]] = "the card refused it"
            return
        for x in items:
            _set(nmc, [x], errors)


def _card(nmc, slot, value):
    ei = slot * 1000
    tc._command(nmc, "card_cmd", ei, [(f"{tc.OID['card_cmd']}.{ei}", "i", value)], wait=60)


# DSP card command per page; a template adds its number
CARD_CMDS = {
    "save": {"t1": 6, "card": 5, "modem": 7, "template": 16},
    "restore": {"t1": 9, "card": 8, "modem": 10, "template": 20},        # what was last saved
    "factory": {"t1": 3, "card": 2, "modem": 4, "template": 12},
    "refresh": {"template": 24},                                        # hand it to its modems
}


def action(nmc, page, inst, what):
    """save | restore | factory | refresh | restart. All but restart work on
    the whole card's T1, modems or template, as the card has them."""
    _check_instance(page, inst)
    if page == "nmc":
        if what != "save":
            raise ValidationError("the management card can only be saved from here")
        return tc.nmc_save(nmc)
    ei, _, tpl = inst.partition(".")
    slot = int(ei) // 1000
    if what == "restart":
        return tc._command(nmc, "hw_cmd", slot, [(f"{tc.OID['hw_cmd']}.{slot}", "i", 4),
                                                 (f"{tc.OID['hw_force']}.{slot}", "i", 1)], wait=20)
    if page not in CARD_CMDS.get(what, {}):
        raise ValidationError(f"unknown action {what!r} for this page")
    _card(nmc, slot, CARD_CMDS[what][page] + int(tpl or 0))


# ---------- the HiPer ARC (command line) ----------
# (name shown, label in the show output, command, kind). Kinds: text, ip, secret,
# "1-10" a range, "A B C" choices, toggle = enable/disable COMMAND.
# {i} is the user, group or network the page is about.

AUTH = [(f"{n} server", f"{n} Server is", f"set authentication {n.lower()}_server", "ip") for n in ("Primary", "Secondary", "Tertiary")] + \
       [(f"{n} secret", None, f"set authentication {n.lower()}_secret", "secret") for n in ("Primary", "Secondary", "Tertiary")] + \
       [(f"{n} port", f"{n} Destination Port is", f"set authentication {n.lower()}_destination_port", "1-65535") for n in ("Primary", "Secondary", "Tertiary")]
YES = "ENABLED DISABLED"
PORTS = "set modem_group {i} "

ARC_PAGES = {
    "system": ("System", ["show system", "show date", "show command settings", "show nmc settings"], [
        ("Name", "System Name", "set system name", "text"),
        ("Location", "System Location", "set system location", "text"),
        ("Contact", "System Contact", "set system contact", "text"),
        ("Name sent when it signs in elsewhere", "System Transmit Authentication Name", "set system transmit_authentication_name", "text"),
        ("Prompt", "Global Prompt", "set command prompt", "text"),
        ("Serial console asks for a login", "Console Login Required", "set command login_required", "YES NO"),
        ("Console idle limit (minutes, 0 = none)", "Console Idle Timeout", "set command idle_timeout", "0-60"),
        ("Lines per page", "Global Terminal Settings Rows", "set command global_terminal_settings_rows", "1-256"),
        ("Pause after each page", "Global Terminal Settings Page-break", "command global_terminal_settings_page_breaks", "toggle"),
        ("Command history length", "History Depth", "set command history", "1-500"),
        ("Chassis awareness", "Chassis Awareness", "nmc chassis_awareness", "toggle"),
        ("Dynamic slot assignment", "Dynamic Slot Assignment", "nmc dynamic_slot_assignment", "toggle"),
        ("Idle rebalancing", "DSA Idle Rebalancing", "nmc dsa_idle_rebalancing", "toggle"),
        ("SNMP forwarding", "SNMP Forwarding", "nmc snmp_forwarding", "toggle"),
    ]),
    "ntp": ("Network time", ["show ntp settings"], [
        ("Get the time from the network", "Status", "ntp", "toggle"),
        ("Primary server", "Primary Server is", "set ntp primary_server", "ip"),
        ("Secondary server", "Secondary Server is", "set ntp secondary_server", "ip"),
        ("Ask every (seconds)", "Polling Interval", "set ntp polling_interval", "64-16284"),
        ("Time zone", "Time Zone", "set timezone", "text"),
        ("Tries", "Max Retransmissions", "set ntp retransmissions", "1-200"),
        ("Wait for an answer (seconds)", "Retransmission  Timeout", "set ntp timeout", "1-60"),
    ]),
    "radius": ("RADIUS sign-in", ["show authentication settings", "show radius settings", "show ip settings", "show security_option settings"], [
        ("Check users in this chassis's own list", "Local Authentication is", "authentication local", "toggle"),
        ("Check users with RADIUS", "Remote Authentication is", "authentication remote", "toggle"),
        *AUTH,
        ("Protocol", "Security Service", "set security_service", "RADIUS TACACSPLUS"),
        ("Wait for an answer (seconds)", "Retransmission  Timeout", "set authentication timeout", "1-60"),
        ("Tries in all", "Max Retransmissions", "set authentication retransmissions", "0-100"),
        ("Tries per server", "Per Server Retry Count", "set authentication per_server_retry_count", "1-30"),
        ("Source port", "Source Port is", "set authentication source_port", "1-65535"),
        ("Source address (0.0.0.0 = automatic)", "IP source address for RADIUS", "set ip application_source_address radius", "ip"),
        ("Order of servers", "Authentication Algorithm", "set radius authentication_algorithm", "ACTIVE_SERVER FALL_THROUGH PREFERRED ROUND_ROBIN"),
        ("Prefer the first server", "Prioritize Auth Server", "set authentication prioritize_flag", YES),
        ("Send vendor attributes", "Vendor Specific Attribute", "set authentication vsa", YES),
        ("Send the service type", "Send service type indication", "authentication send_auth_service_type", "toggle"),
        ("Port number format", "NAS Port Style", "set radius nas_port_format", "DEFAULT FORMAT_ONE STANDARD"),
        ("Port number counts", "Radius NAS-PORT id style", "set radius port_id_style", "CONTINUOUS DENSITY_BASED"),
        ("Attribute style", "Attribute Style", "set radius attribute_style", "STANDARD ASCEND MCI"),
        ("Fill empty attributes", "Fill Null Attributes", "radius fill_null_attributes", "toggle"),
        ("Accept answers from another port", None, "radius ignore_source_port", "toggle"),
        ("Alarm when a sign-in fails", "Authentication Failure Trap State", "radius auth_fail traps", "toggle"),
        ("Remote users may manage over telnet", "Administration by Remote TELNET User", "security_option remote_user_administration telnet", "toggle"),
        ("Remote users may manage over dial-in", "Administration by Remote DialIn User", "security_option remote_user_administration dialin", "toggle"),
    ]),
    "accounting": ("RADIUS call records", ["show accounting settings", "show radius settings"], [
        ("Send to the first group", "The Primary Server Status is", "primary_accounting_server", "toggle"),
        ("Send to the second group", "The Secondary Server Status is", "secondary_accounting_server", "toggle"),
        ("Primary server", "Primary Server is", "set accounting primary_server", "ip"),
        ("Primary secret", None, "set accounting primary_secret", "secret"),
        ("Primary port", "Primary Destination Port is", "set accounting primary_destination_port", "1-65535"),
        ("Secondary server", "Secondary Server is", "set accounting secondary_server", "ip"),
        ("Secondary secret", None, "set accounting secondary_secret", "secret"),
        ("Secondary port", "Secondary Destination Port is", "set accounting secondary_destination_port", "1-65535"),
        ("Source port", "Source Port is", "set accounting source_port", "1-65535"),
        ("A call starts at", "Accounting Start Time", "set accounting start_time", "CONNECTION AUTHENTICATION"),
        ("Record calls that never signed in", "Log Unauthenticated Calls", "set accounting log_unauthenticated_calls", YES),
        ("Call details in the last record", "Call Detail Record in Accounting STOP", "set accounting call_detail_record", YES),
        ("Records for the default user", "Radius Send Acct for Default User", "radius send_acct_for_default_user", "toggle"),
        ("End record for calls that never signed in", "Send Unauthenticated STOP record", "radius send_unauth_acct_record", "toggle"),
        ("Send vendor attributes", "Vendor Specific Attribute", "set accounting vsa", YES),
        ("Updates during a call", "Interim Accounting Interval Status", "radius interim_accounting_interval", "toggle"),
        ("Update every (seconds)", "Interim Accounting Interval", "set radius interim_accounting_interval", "5-3600"),
        ("Wait for an answer (seconds)", "Retransmission  Timeout", "set accounting timeout", "1-60"),
        ("Tries per server", "Per Server Retry Count", "set accounting per_server_retransmissions", "0-30"),
    ]),
    "ppp": ("PPP", ["show ppp settings", "show slip settings"], [
        ("Callers sign in with", "DIAL_IN Users Authenticate", "set ppp receive_authentication", "ANY PAP CHAP PAP_OR_CHAP MS_CHAP MS_CHAPV2 ANY_EXCEPT_MSCHAP ENCRYPTED_ANY EAP RADIUS_EAP_PROXY NONE"),
        ("Offer first", "PPP Authentication Preference", "set ppp authentication_preference", "DEFAULT PAP CHAP MS_CHAP EAP RADIUS_EAP_PROXY"),
        ("PAP tries", "PAP Authentication Retries", "set ppp pap_retries", "1-10"),
        ("DNS servers given to callers come from", "DNS configuration Usage", "set ppp dns_usage", "SYSTEM PPP CLIENT NONE"),
        ("Primary DNS for callers", "Primary PPP DNS Server address", "set ppp pppdns_primary", "ip"),
        ("Secondary DNS for callers", "Secondary PPP DNS  Server address", "set ppp pppdns_secondary", "ip"),
        ("Primary WINS for callers", "Primary NBNS Server address", "set ppp nbns_primary", "ip"),
        ("Secondary WINS for callers", "Secondary NBNS Server address", "set ppp nbns_secondary", "ip"),
        ("Message when a session starts", "PPP session start message", "set ppp session_start_message", "text"),
        ("Largest packet (MTU)", "System MTU", "set ppp system_mtu", "128-1518"),
        ("Several lines per caller (multilink)", "PPP Multilink PPP", "ppp multilink_ppp", "toggle"),
        ("Add and drop lines by demand (BACP)", "PPP BACP and BAP", "ppp bacp_bap", "toggle"),
        ("Hunt group number for extra lines", "PPP Bap Hunt Group Phone Number", "set ppp bap_hunt_group_phone_number", "text"),
        ("Address field compression", "PPP Address Field Compression", "ppp address_field_compression", "toggle"),
        ("Protocol field compression", "PPP Protocol Field Compression", "ppp protocol_field_compression", "toggle"),
        ("Callback", "PPP Negotiated Callback", "ppp negotiated_callback", "toggle"),
        ("RADIUS challenge during PAP", "PPP Process RADIUS Challenge during PAP", "ppp radius_challenge_with_pap", "toggle"),
        ("Receive ACCM", "PPP Receive ACCM", "ppp receive_accm", "toggle"),
        ("PPP offloading to the modem card", "PPP offloading", "ppp offloading", "toggle"),
        ("SLIP offloading to the modem card", "SLIP offloading", "slip offloading", "toggle"),
    ]),
    "connection": ("Welcome and sign-in", ["show connection settings", "show telnet settings"], [
        ("Service prompt", "Service Prompt", "set connection service", "text"),
        ("Command prompt", "Command Prompt", "set connection command_prompt", "text"),
        ("Manager prompt", "Manage Prompt", "set connection manage", "text"),
        ("Welcome message", None, "set connection message", "text"),
        ("Default user", "Global User Name", "set connection user_name", "text"),
        ("Managers may dial in", "Manage User Dialin Access", "set connection manage_user_access", YES),
        ("Pick a login host", "Host Selection Method", "set connection host_select", "ROUND_ROBIN RANDOM"),
        ("Login host timeout (seconds)", "Login Host Connect Timeout", "set connection login_host_timeout", "1-600"),
        ("Dial-on-demand tries", "Ondemand Connection Retry Count", "set connection ondemand_retries", "0-500"),
        ("Dial-on-demand retry after (seconds)", "Ondemand Connection Retry Interval", "set connection ondemand_retry_interval", "0-600"),
        ("Only listed clients may telnet in", "TELNET Client Access", "telnet client_access", "toggle"),
        ("Telnet escape character", "TELNET Escape", "telnet escape", "toggle"),
        ("\"Trying\" message", "TELNET Trying Message", "telnet trying_message", "toggle"),
        ("Disconnect message", "TELNET Disconnect Message", "telnet disconnect_message", "toggle"),
    ]),
    "dns": ("DNS", ["show dns settings"], [
        ("Domain name", "Domain Name", "set dns domain_name", "text"),
        ("Tries per server", "Number Retries per Server", "set dns number_retries", "1-5"),
        ("Wait for an answer (seconds)", "Timeout Period in Seconds", "set dns timeout", "1-60"),
        ("Remember answers", "Caching", "set dns cache", YES),
        ("Remember failures", "Negative Caching", "set dns ncache", YES),
        ("Rotate hosts", "Host Rotation", "dns host_rotation", "toggle"),
        ("Rotate servers", "Round Robin", "dns round_robin", "toggle"),
    ]),
    "ip": ("IP", ["show ip settings", "show ip routing settings"], [
        ("Forward packets", "IP Forwarding", "ip forwarding", "toggle"),
        ("Routing", "IP Router Administrative Status", "ip routing", "toggle"),
        ("RIP", "IP RIP", "ip rip", "toggle"),
        ("Static routes to remote sites", "IP Static Remote Routes", "ip static_remote_routes", "toggle"),
        ("Router ID", "IP Router ID", "set ip routing router_id", "ip"),
        ("Answer ARP for every caller's address", "IP proxy ARP for all dialin addresses", "ip proxy_arp_all_dialin", "toggle"),
        ("Give out pool addresses in turn", "IP Address Pool Round Robin", "ip address_pool_round_robin", "toggle"),
        ("Pool address filtering", "IP Address Pool Filtering", "ip address_pool_filtering", "toggle"),
        ("Check callers' source address", "Source IP Address Filter", "ip source_address_filter", "toggle"),
        ("\"Unreachable\" for unused pool addresses", "Send ICMP Host Unreachable for Pool", "ip send_host_unreach_for_pool", "toggle"),
        ("Answer directed broadcasts", "IP Respond to Directed Broadcast packets", "ip respond_to_directed_bcast", "toggle"),
        ("Forward directed broadcasts", "IP Directed Broadcast Forwarding", "ip directed_bcast_forwarding", "toggle"),
        ("Address for unnumbered links", "IP local address for unnumbered links", "set ip unnumbered_link local_address", "ip"),
        ("Source address for syslog", "IP source address for SYSLOG", "set ip application_source_address syslog", "ip"),
    ]),
    "lan": ("Ethernet network", ["show ip network {i} settings"], [
        ("Broadcast style", "Broadcast Algorithm", "set ip network {i} broadcast_algorithm", "BSD IETF"),
        ("Largest reassembled packet", "Max Reassembly Size", "set ip network {i} reassembly_maximum_size", "0-65535"),
        ("Routing metric", "IP Routing Metric", "set ip network {i} routing_metric", "1-16"),
        ("RIP export metric", "RIP Interface Export Metric", "set ip network {i} rip_export_metric", "0-15"),
    ]),
    "protect": ("Protection and alarms", ["show ip security settings", "show icmp settings", "show tcp settings", "show telnet settings",
                                        "show security_option settings", "show snmp settings", "show health_trap settings",
                                        "show service_loss_busyout settings"], [
        ("Drop fragments with offset 1", "Drop All Fragoffset1", "ip security_option drop_all_fragoffset1", "toggle"),
        ("Drop TCP fragments with offset 1", "Drop TCP Fragoffset1", "ip security_option drop_tcp_fragoffset1", "toggle"),
        ("Refuse packets with IP options", "Disallow All Header Options", "ip security_option disallow_all_header_options", "toggle"),
        ("Refuse source-routed packets", "Disallow Source Route Options", "ip security_option disallow_source_route_options", "toggle"),
        ("SNMP may read the user list", "SNMP User Access", "security_option snmp user_access", "toggle"),
        ("Alarm on a wrong SNMP community", "Authentication Traps", "snmp authentication traps", "toggle"),
        ("Regular \"still alive\" alarm", "Health Trap", "health_trap", "toggle"),
        ("Every (minutes)", "Health Trap Interval (in minutes)", "set health_trap interval", "1-1440"),
        ("Busy out the lines when RADIUS is gone", "RADIUS Busyout", "service_loss_busyout radius", "toggle"),
        ("Check RADIUS every", "RADIUS Busyout Frequency", "set service_loss_busyout radius frequency", "1-200"),
        ("Busy out the lines when pings fail", "PING Busyout", "service_loss_busyout ping", "toggle"),
        ("Log ICMP", "ICMP Logging", "icmp logging", "toggle"),
        ("Announce itself as a router", "ICMP Router Advertise", "icmp router_advertise", "toggle"),
        ("TCP keep-alives", "Keep-Alives", "tcp keepalives", "toggle"),
        ("Keep-alive every (seconds)", "Keep-Alive Interval", "set tcp keepalive_interval", "1-2147483"),
        ("Nagle algorithm", "Nagle Algorithm", "tcp nagle_algorithm", "toggle"),
        ("TCP connections at most", "Maximum Connections", "set tcp maximum_connections", "0-4096"),
        ("Rlogin escape character", "RLOGIN Escape", "rlogin escape", "toggle"),
    ]),
    "ports": ("Dial-in ports", ["show interface {p} settings"], [
        ("Calls", "Access", PORTS + "access", "TWO_WAY DIAL_IN DIAL_OUT"),
        ("For", "Port Type", PORTS + "type", "LOGIN_NETWORK LOGIN NETWORK"),
        ("How a caller is greeted", "Connection Type", PORTS + "connection_type", "NORMAL PPP_ONLY NO_PROMPT PROMPT_USER_ONLY DIRECT_NET DIRECT_CONN"),
        ("Protocol", "Protocol", PORTS + "protocol", "PPP SLIP"),
        ("Welcome message", "Message", PORTS + "message", "text"),
        ("Login prompt", "Prompt", PORTS + "prompt", "text"),
        ("Password prompt", "Password Prompt", PORTS + "password_prompt", "text"),
        ("Time to sign in (seconds)", "Prompt Timeout", PORTS + "prompt_timeout", "5-600"),
        ("Wait before the prompt", "Prompt Delay", PORTS + "prompt_delay", "0-100"),
        ("Characters", "Character Mode", PORTS + "character_mode", "NO_PARITY_EIGHT_BIT NO_PARITY_SEVEN_BIT EVEN_SEVEN_BIT ODD_SEVEN_BIT"),
        ("Skip the sign-in for", "Disable Authentication for call type", PORTS + "disable_authentication", "NONE PPP ASYNC_PPP SYNC_PPP"),
        ("Login host", "Host Type", PORTS + "host_type", "SELECT SPECIFIED PROMPT"),
        ("Login host address", "Host Address", PORTS + "host_address", "ip"),
        ("Login service", "Login Service", PORTS + "login_service", "TELNET RLOGIN CLEARTCP"),
        ("Login port", "TCP Port", PORTS + "tcp_port", "1-65535"),
        ("Prompt from", "Prompt Style", PORTS + "prompt_style", "LOCAL REMOTE"),
        ("Check the number dialed or calling first", "DNIS Authentication", PORTS + "dnis_authentication", "DISABLED PREFERRED REQUIRED"),
        ("Which number", "DNIS Authentication Type", PORTS + "dnis_auth_type", "DNIS ANI"),
        ("When", "DNIS Authentication Time", PORTS + "dnis_auth_time", "BEFORE_ANSWER AFTER_CONNECT"),
        ("Wait for that answer (seconds)", "DNIS Authentication Timeout", PORTS + "dnis_timeout", "0-60"),
        ("PPP echo every (seconds, 0 = never)", "PPP Echo Interval", PORTS + "ppp_echo_request", "0-5000"),
        ("Dial prefix", "Dial Prefix", PORTS + "dial_prefix", "text"),
        ("Modem init script", "Init Script", PORTS + "init_script", "text"),
    ]),
    "user": ("Dial-in user", ["show user {i}"], [
        ("Modem group", "Modem Group", "set user {i} modem_group", "text"),
        ("Message at sign-in", "Message", "set user {i} message", "text"),
        ("Longest session (seconds, 0 = no limit)", "Session Timeout in seconds", "set user {i} session_timeout", "0-86400"),
        ("Hang up after idle (seconds, 0 = never)", "Idle Timeout in seconds", "set user {i} idle_timeout", "0-86400"),
        ("Callback", "Callback Type", "set user {i} callback_type", "NORMAL ANI DYNAMIC STATIC"),
        ("Hang up under this traffic (bytes, 0 = never)", "Traffic Threshold", "set user {i} traffic_threshold", "0-99999"),
        ("Phone number", "Phone Number", "set user {i} phone_number", "text"),
        ("Protocol", "Network Service", "set network user {i} network_service", "PPP SLIP FR_1490"),
        ("IP address is", "Address Selection", "set network user {i} ip address_selection", "ASSIGN NEGOTIATE"),
        ("Fixed IP address (0.0.0.0/H = from the pool)", "Remote IP Address", "set network user {i} ip remote_ip_address", "net"),
        ("Header compression", "Header Compression", "set network user {i} header_compression", "TCPIP NONE"),
        ("Largest packet (MTU)", "MTU", "set network user {i} mtu", "64-8192"),
        ("Routing", "IP Routing", "set network user {i} ip routing", "NONE SEND LISTEN BOTH"),
        ("Route everything to this user", "Default Route Option", "set network user {i} ip default_route_option", "DISABLE ENABLE"),
        ("Compression", "Compression Algorithm", "set network user {i} ppp compression_algorithm", "AUTO STAC MICROSOFT ASCEND DEFLATE NONE"),
        ("Lines at once", "Max Channels", "set network user {i} ppp max_channels", "0-16"),
        ("Encryption", "Encryption Algorithm", "set network user {i} ppp encryption_algorithm", "NONE AUTO MICROSOFT_40BIT REQUIRED"),
        ("Ask CHAP again every (seconds, 0 = never)", "Periodic CHAP Timeout", "set network user {i} ppp periodic_chap_timeout", "0-65535"),
        ("Primary DNS server", "Primary DNS Server", "set network user {i} ppp primary_dns_server", "ip"),
        ("Secondary DNS server", "Secondary DNS Server", "set network user {i} ppp secondary_dns_server", "ip"),
    ]),
}

# tables with rows that come and go: (title, show command, add, delete)
ARC_LISTS = {
    "pools": ("Address pools", "list ip pools", "add ip pool {name} initial_pool_address {address} size {size}", "delete ip pool {name}"),
    "dnsservers": ("DNS servers", "list dns servers", "add dns server {address} name {name} preference {order}", "delete dns server preference {order}"),
    "routes": ("Routes", "list ip routes", "add ip route {network} gateway {address} metric {metric}", "delete ip route {network}"),
    "gateway": ("Default gateway", "list ip routes", "add ip defaultroute gateway {address} metric {metric}", "delete ip defaultroute gateway {address}"),
    "communities": ("SNMP communities of the ARC", "list snmp communities", "add snmp community {name} address {address} access {access}", "delete snmp community {name}"),
    "syslogs": ("Syslog servers", "list syslogs", "add syslog {address} loglevel {level}", "delete syslog {address}"),
}
_FIELD = {
    "name": (r"[A-Za-z0-9._-]{1,32}", "a name without spaces"),
    "address": (r"\d{1,3}(\.\d{1,3}){3}", "an IPv4 address"),
    "network": (r"\d{1,3}(\.\d{1,3}){3}(/([A-Ch-cH]|\d{1,2}))?", "a network such as 192.0.2.0/24"),
    "size": (r"[1-9]\d{0,3}", "a number"), "metric": (r"1?\d", "0 to 19"), "order": (r"[1-9]\d?", "1 to 99"),
    "access": (r"ro|rw|adm", "ro, rw or adm"), "level": (r"common|critical|unusual|verbose", "a log level"),
}


def _clean(v):
    v = re.sub(r"\s*\(D\)\s*$", "", v.strip())
    m = re.fullmatch(r"(\d+) seconds", v)
    return m.group(1) if m else v


def _word(v):
    """ROUND-ROBIN, "TWELVE HOURS" and "ON" as the commands spell them."""
    v = re.sub(r"[-\s]+", "_", (v or "").strip().upper())
    return {"ON": "ENABLED", "OFF": "DISABLED"}.get(v, v.replace("_HOURS", "_HR").replace("_HOUR", "_HR"))


def show_values(text):
    """`show` output -> {label: value}. The label may or may not end in a colon."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*(\S.*?)\s*:(?:\s+(.*))?$", line) or re.match(r"\s*(\S.*?)\s{2,}(\S.*)$", line)
        if m:
            out.setdefault(re.sub(r"\s+", " ", m.group(1)).lower(), _clean(m.group(2) or ""))
    return out


def _arc_name(v):
    v = str(v or "")
    if not re.fullmatch(r"[A-Za-z0-9._@:/-]{1,64}", v):
        raise ValidationError("pick a user or group first")
    return v


def arc_read(run, page, inst=""):
    """run(command) -> output."""
    if page not in ARC_PAGES:
        raise ValidationError(f"unknown settings page {page!r}")
    title, shows, fields = ARC_PAGES[page]
    port = ""
    if page == "ports":
        m = re.match(r"slot:(\d+)", inst or "")
        first = re.search(r"slot:\d+/mod:\d+", run(f"show modem_group {_arc_name(inst)}"))
        port = first.group(0) if first else f"slot:{m.group(1) if m else 13}/mod:1"
    vals = {}
    for c in shows:
        c = c.replace("{p}", port)
        for k, v in show_values(run(c.replace("{i}", _arc_name(inst)) if "{i}" in c else c)).items():
            vals.setdefault(k, v)
    rows = []
    for name, label, cmd, kind in fields:
        v = vals.get(re.sub(r"\s+", " ", label).lower()) if label else None
        if label and v is None:
            continue
        row = {"id": cmd, "name": name, "value": v or ""}
        if kind == "toggle":
            row.update(type="enum", choices=[["ENABLED", "on"], ["DISABLED", "off"]], value=_word(v))
        elif re.fullmatch(r"\d+-\d+", kind):
            lo, hi = map(int, kind.split("-"))
            row.update(type="int", min=lo, max=hi)
        elif kind in ("text", "ip", "secret", "net"):
            row["type"] = kind
            if kind == "ip" and "(" in row["value"]:
                row["value"] = row["value"].split("(")[0].strip()
        else:
            opts = kind.split()
            row.update(type="enum", choices=[[o, o.replace("_", " ").lower()] for o in opts], value=_word(v))
            if row["value"] not in opts:       # ENABLED in show, ENABLE in set
                row["value"] = next((o for o in opts if row["value"].startswith(o)), row["value"])
        if label is None and kind != "secret":
            row["unread"] = True
        rows.append(row)
    return {"groups": [{"name": title, "settings": rows}]}


def arc_commands(page, inst, changes):
    fields = {f[2]: f for f in ARC_PAGES.get(page, (0, 0, []))[2]}
    cmds = []
    for cid, v in changes.items():
        if cid not in fields:
            raise ValidationError(f"unknown setting {cid}")
        name, _, cmd, kind = fields[cid]
        v = str(v if v is not None else "").strip()
        if "{i}" in cmd:
            cmd = cmd.replace("{i}", _arc_name(inst))
        if kind == "toggle":
            if v not in ("ENABLED", "DISABLED"):
                raise ValidationError(f"{name}: on or off")
            cmds.append(f"{'enable' if v == 'ENABLED' else 'disable'} {cmd}")
            continue
        if re.fullmatch(r"\d+-\d+", kind):
            lo, hi = map(int, kind.split("-"))
            if not v.isdigit() or not lo <= int(v) <= hi:
                raise ValidationError(f"{name} must be a number from {lo} to {hi}")
        elif kind == "ip":
            if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", v) or any(int(x) > 255 for x in v.split(".")):
                raise ValidationError(f"{name} must be an IPv4 address")
        elif kind == "net":
            if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}(/([A-CHa-ch]|\d{1,2}))?", v):
                raise ValidationError(f"{name} must be an address such as 192.0.2.7/H")
        elif kind == "secret":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,15}", v):
                raise ValidationError(f"{name}: 1 to 15 letters, digits, dots or dashes")
        elif kind == "text":
            if not v.isprintable() or not v.isascii() or '"' in v or len(v) > 200:
                raise ValidationError(f"{name}: up to 200 plain characters, no double quotes")
            v = f'"{v}"'
        elif v not in kind.split():
            raise ValidationError(f"{name}: not one of its choices")
        cmds.append(f"{cmd} {v}")
    if not cmds:
        raise ValidationError("nothing to change")
    return cmds


def arc_unchanged(run, page, inst, changes):
    """After the commands: names of settings that still show another value."""
    now = {r["id"]: r for g in arc_read(run, page, inst)["groups"] for r in g["settings"]}
    return [r["name"] for cid, v in changes.items() if (r := now.get(cid)) and r["type"] != "secret"
            and not r.get("unread") and str(r["value"]).strip() != str(v).strip()]


def list_command(key, what, values):
    if key not in ARC_LISTS or what not in ("add", "delete"):
        raise ValidationError("unknown list")
    cmd = ARC_LISTS[key][2 if what == "add" else 3]
    for f in re.findall(r"\{(\w+)\}", cmd):
        pattern, hint = _FIELD[f]
        v = str((values or {}).get(f, "")).strip()
        if not re.fullmatch(pattern, v):
            raise ValidationError(f"{f}: {hint}")
        cmd = cmd.replace("{" + f + "}", v)
    return cmd


def list_fields(key, what="add"):
    return re.findall(r"\{(\w+)\}", ARC_LISTS[key][2 if what == "add" else 3])


def set_clocks(run, nmc):
    """This server's local time for the ARC and the NMC."""
    now = time.localtime()
    out = run(time.strftime("set date %d-%b-%Y time %H:%M:%S", now).lower())
    if tc.ARC_ERROR_RE.search(out):
        raise tc.TcError("the HiPer ARC refused the date: " + " ".join(out.split())[:120])
    if nmc:
        ids = {s["name"]: s["oid"] for g in _groups("nmc") for s in g["settings"]}
        bad = [r for r in write(nmc, "nmc", ["nmc"], {ids["System Date"]: time.strftime("%m/%d/%y", now)}) if not r["ok"]]
        # the seconds have moved on by the time it is read back
        nmc.set([(ids["System Time"], "s", time.strftime("%H:%M:%S"))])
        if bad:
            raise tc.TcError("the management card refused the date")
