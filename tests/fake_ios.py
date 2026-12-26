"""Fake Cisco IOS devices over plain TCP (the app's telnet client refuses
all options, so no negotiation is needed). One listener per device.

Usage: fake_ios.py BASEPORT [--down NAME ...] [--auth user:pw[:>]] [--motd TEXT]
                   [--snmp COMMUNITY]   (SNMPv2c agents on BASEPORT+100+n)
Writes the matching devices list to stdout as JSON (for config.json).
"""
import json
import math
import re
import socket
import sys
import threading
import time

T0 = time.time()

# ---- topology -------------------------------------------------------------
# managed devices: name -> role, interfaces [(ifname, ip, mask, desc, bw_kbps)]
DEV = {
    "BELL-VG": ("router", [
        ("GigabitEthernet0/0", "172.30.0.1", "255.255.255.252", "fiber to the office", 1000000),
        ("GigabitEthernet0/1", None, None, "trunk to CORE-SW", 1000000),
        ("GigabitEthernet0/2", "172.30.9.1", "255.255.255.0", "roof radio mgmt", 1000000),
        ("GigabitEthernet0/3", "203.0.113.2", "255.255.255.252", "ISP uplink", 1000000),
        ("GigabitEthernet0/4", "172.30.0.13", "255.255.255.252", "radio backup to the office", 100000),
        ("GigabitEthernet0/5", "172.30.0.21", "255.255.255.252", "radio to the barn", 100000),
        ("GigabitEthernet0/6", "172.23.0.1", "255.255.255.0", "backbone segment", 1000000),
        ("Loopback0", "172.31.255.1", "255.255.255.255", "", 8000000),
    ] + [(f"GigabitEthernet0/1.{v}", f"172.20.{v}.1", "255.255.255.0", f"vlan {v}", 1000000)
         for v in (10, 20, 30, 40, 50, 60, 70, 80)]),
    "CORE-SW": ("switch", [
        ("GigabitEthernet1/0/1", None, None, "uplink to BELL-VG", 1000000),
        ("GigabitEthernet1/0/2", None, None, "to BENCH-SW", 1000000),
        ("GigabitEthernet1/0/3", None, None, "", 1000000),
        ("GigabitEthernet1/0/4", None, None, "", 1000000),
        ("GigabitEthernet1/0/5", None, None, "desk phone 3230", 100000),
        ("GigabitEthernet1/0/6", None, None, "desk phone 3231", 1000000),
    ] + [(f"Vlan{v}", f"172.20.{v}.2", "255.255.255.0", "", 1000000)
         for v in (10, 20, 30, 40, 50, 60, 70, 80)]),
    "BENCH-SW": ("switch", [
        ("GigabitEthernet1/0/1", None, None, "to CORE-SW", 1000000),
        ("Vlan10", "172.20.10.3", "255.255.255.0", "", 1000000),
    ]),
    "OFFICE-RT": ("router", [
        ("GigabitEthernet0/0/0", "172.30.0.2", "255.255.255.252", "fiber to the bell room", 1000000),
        ("GigabitEthernet0/0/1", None, None, "trunk to OFFICE-SW", 1000000),
        ("GigabitEthernet0/0/2", "172.30.0.14", "255.255.255.252", "radio backup to the bell room", 100000),
        ("GigabitEthernet0/0/3", "172.30.0.5", "255.255.255.252", "radio to the club", 100000),
        ("GigabitEthernet0/0/4", "172.23.0.2", "255.255.255.0", "backbone segment", 1000000),
    ] + [(f"GigabitEthernet0/0/1.{v}", f"172.21.{v}.1", "255.255.255.0", f"vlan {v}", 1000000)
         for v in (10, 20, 30, 40, 50)]),
    "OFFICE-SW": ("switch", [
        ("GigabitEthernet1/0/1", None, None, "uplink to OFFICE-RT", 1000000),
    ] + [(f"Vlan{v}", f"172.21.{v}.2", "255.255.255.0", "", 1000000)
         for v in (10, 20, 30, 40, 50)]),
    "CLUB-RT": ("router", [
        ("GigabitEthernet0/0", "172.30.0.6", "255.255.255.252", "radio to the office", 100000),
        ("GigabitEthernet0/1", "172.30.0.9", "255.255.255.252", "radio to the barn", 100000),
        ("GigabitEthernet0/2", "172.23.0.3", "255.255.255.0", "backbone segment", 1000000),
        ("GigabitEthernet0/3", "172.22.1.1", "255.255.255.0", "site LAN", 1000000),
    ]),
    "BARN-RT": ("router", [
        ("GigabitEthernet0/0", "172.30.0.10", "255.255.255.252", "radio to the club", 100000),
        ("GigabitEthernet0/1", "172.30.0.22", "255.255.255.252", "radio to the bell room", 100000),
    ]),
}
DEFAULTS = {"BELL-VG": "203.0.113.1", "OFFICE-RT": "172.30.0.1",
            "CLUB-RT": "172.30.0.5", "BARN-RT": "172.30.0.21"}

# physical links (a, a_if, b, b_if, proto); b may be unmanaged
LINKS = [
    ("BELL-VG", "GigabitEthernet0/0", "OFFICE-RT", "GigabitEthernet0/0/0", "cdp"),
    ("BELL-VG", "GigabitEthernet0/4", "OFFICE-RT", "GigabitEthernet0/0/2", "cdp"),
    ("BELL-VG", "GigabitEthernet0/1", "CORE-SW", "GigabitEthernet1/0/1", "cdp"),
    ("CORE-SW", "GigabitEthernet1/0/2", "BENCH-SW", "GigabitEthernet1/0/1", "cdp"),
    ("OFFICE-RT", "GigabitEthernet0/0/1", "OFFICE-SW", "GigabitEthernet1/0/1", "cdp"),
    ("OFFICE-RT", "GigabitEthernet0/0/3", "CLUB-RT", "GigabitEthernet0/0", "cdp"),
    ("CLUB-RT", "GigabitEthernet0/1", "BARN-RT", "GigabitEthernet0/0", "cdp"),
    ("BARN-RT", "GigabitEthernet0/1", "BELL-VG", "GigabitEthernet0/5", "cdp"),
    # unmanaged point-to-point radio, LLDP only
    ("BELL-VG", "GigabitEthernet0/2", "ROOF-RADIO", "eth0", "lldp"),
    # unmanaged access point off the club LAN
    ("CLUB-RT", "GigabitEthernet0/3", "CLUB-AP", "Gi0", "cdp"),
    # desk phones: a Cisco one over CDP, a Polycom over LLDP
    ("CORE-SW", "GigabitEthernet1/0/5", "SEP00AABBCC3230", "Port 1", "cdp"),
    ("CORE-SW", "GigabitEthernet1/0/6", "Polycom-3231", "1", "lldp"),
]
UNMANAGED_IP = {"ROOF-RADIO": "172.30.9.5", "CLUB-AP": "172.22.1.20",
                "SEP00AABBCC3230": "172.20.10.51", "Polycom-3231": "172.20.10.52"}
UNMANAGED_PLATFORM = {"ROOF-RADIO": ("Acme PTP 500", "B"),
                      "CLUB-AP": ("cisco AIR-AP2802I", "Trans-Bridge"),
                      "SEP00AABBCC3230": ("Cisco IP Phone SPA504G", "Host Phone Two-port Mac Relay"),
                      "Polycom-3231": ("Polycom VVX 600", "B,T")}


def ip_of(dev, ifname):
    for n, ip, *_ in DEV[dev][1]:
        if n == ifname:
            return ip
    return next((ip for _, ip, *_ in DEV[dev][1] if ip), "10.0.0.1")


# ---- command output ---------------------------------------------------------
def rate(dev, ifname):
    """Deterministic, gently varying bits/sec per interface."""
    h = sum(map(ord, dev + ifname))
    base = (h % 17 + 1) * 2.5e5
    return base, (h % 7 + 1) * 1.5e5


def counters(dev, ifname, now):
    bi, bo = rate(dev, ifname)
    t = now - T0
    h = sum(map(ord, ifname))
    # integral of base*(1+0.6 sin) so the sparkline has shape
    w = 2 * math.pi / (60 + h % 45)
    in_b = int((bi * t + bi * 0.6 * (1 - math.cos(w * t)) / w) / 8) + 10_000_000
    out_b = int((bo * t + bo * 0.6 * (1 - math.cos(w * t + 1)) / w) / 8) + 7_000_000
    return in_b, out_b


# a shaped ISP uplink that drops a few packets a second when it bursts (enough
# for an alert) and a radio link that loses the odd one (charted, no alert)
DROPPY = {("BELL-VG", "GigabitEthernet0/3"): (0.0, 3.0),
          ("BELL-VG", "GigabitEthernet0/5"): (0.3, 0.0)}


def drops(dev, ifname, now):
    """(input drops, output drops) counters: rate * (1 + sin/2) integrated, so
    the uplink stays above the alert line and the radio below it."""
    ri, ro = DROPPY.get((dev, ifname), (0, 0))
    t = now - T0
    w = 2 * math.pi / 90
    f = lambda r: int(r * (t + 0.5 * (1 - math.cos(w * t)) / w)) + (17 if r else 0)
    return f(ri), f(ro)


def show_interfaces(dev, down):
    out = []
    now = time.time()
    for n, ip, mask, desc, bw in DEV[dev][1]:
        unused = not desc and not ip and n.startswith("GigabitEthernet1/0/")
        if unused:
            out.append(f"{n} is down, line protocol is down (notconnect) ")
        else:
            out.append(f"{n} is up, line protocol is up " +
                       ("(connected)" if DEV[dev][0] == "switch" and "Vlan" not in n else ""))
        out.append("  Hardware is Gigabit Ethernet, address is 0011.2233.4455")
        if desc:
            out.append(f"  Description: {desc}")
        if ip:
            plen = bin(int.from_bytes(socket.inet_aton(mask), "big")).count("1")
            out.append(f"  Internet address is {ip}/{plen}")
        out.append(f"  MTU 1500 bytes, BW {bw} Kbit/sec, DLY 10 usec,")
        out.append("     reliability 255/255, txload 1/255, rxload 1/255")
        if n.startswith("Gig") and "." not in n:
            out.append("  Full-duplex, 1000Mb/s, media type is RJ45")
        di, do = drops(dev, n, now)
        out.append(f"  Input queue: 0/75/{di}/0 (size/max/drops/flushes); Total output drops: {do}")
        ib, ob = counters(dev, n, now) if not unused else (0, 0)
        bi, bo = rate(dev, n) if not unused else (0, 0)
        out.append(f"  5 minute input rate {int(bi)} bits/sec, {int(bi / 4000)} packets/sec")
        out.append(f"  5 minute output rate {int(bo)} bits/sec, {int(bo / 4000)} packets/sec")
        out.append(f"     {ib // 500} packets input, {ib} bytes, 0 no buffer")
        errs = int((now - T0) / 20) if (dev, n) == ("BARN-RT", "GigabitEthernet0/1") else 0
        out.append(f"     {errs} input errors, {errs} CRC, 0 frame, 0 overrun, 0 ignored")
        out.append(f"     {ob // 500} packets output, {ob} bytes, 0 underruns")
        out.append("     0 output errors, 0 collisions, 0 interface resets")
    return "\r\n".join(out)


def show_ip_int_brief(dev):
    out = ["Interface              IP-Address      OK? Method Status                Protocol"]
    for n, ip, *_ in DEV[dev][1]:
        out.append(f"{n:<22} {ip or 'unassigned':<15} YES manual up                    up      ")
    return "\r\n".join(out)


def running_config(dev):
    out = [f"hostname {dev}", "!"]
    for n, ip, mask, desc, _ in DEV[dev][1]:
        out.append(f"interface {n}")
        if desc:
            out.append(f" description {desc}")
        if "." in n:
            out.append(f" encapsulation dot1Q {n.rsplit('.', 1)[1]}")
        out.append(f" ip address {ip} {mask}" if ip else " no ip address")
        out.append("!")
    if dev in DEFAULTS:
        out.append(("ip default-gateway " if DEV[dev][0] == "switch" else
                    "ip route 0.0.0.0 0.0.0.0 ") + DEFAULTS[dev])
    out.append("snmp-server community fake-secret-community RO")
    with VOICE_LOCK:
        for h, kids in EXTRA[dev].items():
            out += [h, *kids, "!"]
    out.append("end")
    return "\r\n".join(out)


def neighbors(dev, proto):
    out = []
    for a, aif, b, bif, p in LINKS:
        for me, mif, peer, pif in ((a, aif, b, bif), (b, bif, a, aif)):
            if me != dev or p != proto:
                continue
            pip = UNMANAGED_IP.get(peer) or ip_of(peer, pif)
            if peer in UNMANAGED_PLATFORM:
                plat, caps = UNMANAGED_PLATFORM[peer]
            elif DEV[peer][0] == "router":
                plat, caps = "cisco ISR4331/K9", "Router Switch IGMP"
            else:
                plat, caps = "cisco C9300-48P", "Switch IGMP"
            if proto == "cdp":
                out.append("-------------------------\r\n"
                           f"Device ID: {peer}.lab.example\r\nEntry address(es): \r\n"
                           f"  IP address: {pip}\r\nPlatform: {plat},  Capabilities: {caps} \r\n"
                           f"Interface: {mif},  Port ID (outgoing port): {pif}\r\n"
                           "Holdtime : 150 sec\r\n")
            else:
                short = re.sub(r"^GigabitEthernet", "Gi", mif)
                out.append("------------------------------------------------\r\n"
                           f"Local Intf: {short}\r\nChassis id: 0418.d6aa.bbcc\r\n"
                           f"Port id: {pif}\r\nPort Description: data\r\n"
                           f"System Name: {peer}\r\n\r\nSystem Description: \r\n{plat}\r\n\r\n"
                           f"Time remaining: 101 seconds\r\nSystem Capabilities: B,W\r\n"
                           f"Enabled Capabilities: {caps}\r\nManagement Addresses:\r\n"
                           f"    IP: {pip}\r\n")
    if proto == "lldp" and not out:
        return "% LLDP is not enabled"
    return "".join(out)


# ---- the voice gateway: BELL-VG's phone side ---------------------------
# Kept as blocks {header: [lines]} that config mode really edits, so a test
# can apply a dial plan and read it back out of "show running-config".
VOICE_LOCK = threading.Lock()
VOICE_CFG = """\
isdn switch-type primary-ni
controller T1 0/3/0
 framing esf
 linecode b8zs
 clock source line
 cablelength long 0db
 channel-group 1 timeslots 1-17 speed 64
 pri-group timeslots 18-24
interface Serial0/3/0:23
 no ip address
 encapsulation hdlc
 isdn switch-type primary-ni
 isdn incoming-voice voice
voice register global
 mode cme
 source-address 172.20.10.1 port 5060
 max-dn 50
 max-pool 20
voice register dn 1
 number 3230
 name Front desk
voice register dn 2
 number 3231
 name Workbench
voice register pool 1
 id mac 00AA.BBCC.3230
 number 1 dn 1
 username 3230 password fake-phone-secret
 codec g711ulaw
voice register pool 2
 id mac 0004.F2CC.3231
 number 1 dn 2
 codec g711ulaw
application
 service operator flash:playback.tcl
  param prompt flash:welcome.au
voice-port 0/0/0
 description red wall phone
 station-id number 3200
 caller-id enable
voice-port 0/0/1
 description test set
 station-id number 3201
voice-port 0/3/0:23
dial-peer voice 1 pots
 destination-pattern 3200
 port 0/0/0
dial-peer voice 2 pots
 destination-pattern 3201
 port 0/0/1
dial-peer voice 1500 voip
 service operator
 destination-pattern 3299
 session target ipv4:172.20.10.1
 codec g711ulaw
ephone-dn 1
 number 3240
 name Shop 7960
ephone 1
 mac-address 00AA.BBCC.3240
 type 7960
 button 1:1
telephony-service
 max-ephones 10
 max-dn 20
 ip source-address 172.20.10.1 port 2000
"""


def _load_blocks(text):
    out = {}
    for line in text.splitlines():
        if line.startswith(" "):
            out[header].append(line)
        else:
            header = line
            out[header] = []
    return out


EXTRA = {d: {} for d in DEV}            # header -> child lines, per device
EXTRA["BELL-VG"] = _load_blocks(VOICE_CFG)
APPLIED = {d: [] for d in DEV}          # every config line typed, in order
_BLOCK = re.compile(r"(interface|dial-peer voice|voice-port|voice (register|translation|hunt|class|service)"
                    r"|ephone(-dn)? |telephony-service|controller|sip-ua|application|line |router |trunk group"
                    r"|vlan |ip dhcp pool)")
_SINGLE = {"description", "number", "name", "port", "destination-pattern", "preference",
           "codec", "connection", "session", "pilot", "list", "timeout"}


def config_line(dev, st, cmd):
    """One line typed in config mode -> output. Blocks are really edited;
    everything else is accepted and only noted."""
    line, blocks = cmd.strip(), EXTRA[dev]
    with VOICE_LOCK:
        if line == "exit":
            st["mode"] = "config" if st["mode"] != "config" else "exec"
            return ""
        APPLIED[dev].append(line)
        if re.match(r"bogus\b", line):
            return "                ^\r\n% Invalid input detected at '^' marker."
        if line.startswith("no ") and _BLOCK.match(line[3:]):
            gone = line[3:]
            for h in [h for h in blocks if h == gone or h.startswith(gone + " ")]:
                del blocks[h]
            return ""
        if _BLOCK.match(line):
            have = [h for h in blocks if h == line or line.startswith(h + " ") or h.startswith(line + " ")]
            header = have[0] if have else line
            if not (header.startswith("interface ") and header.split()[1] in
                    [i[0] for i in DEV[dev][1]]):
                blocks.setdefault(header, [])
            st["mode"] = ("block", header)
            return ""
        if st["mode"] == "config":
            return ""
        kids = blocks.get(st["mode"][1])
        if kids is None:
            return ""
        if line.startswith("no "):
            kids[:] = [k for k in kids if not (k.strip() + " ").startswith(line[3:] + " ")]
        else:
            word = line.split()[0]
            if word in _SINGLE:
                key = line.split()[:2] if word == "session" else [word]
                kids[:] = [k for k in kids if k.split()[:len(key)] != key]
            if " " + line not in kids:
                kids.append(" " + line)
        return ""


ISDN = "\r\n".join([
    "ISDN Se0/3/0:23, Channel [1-24]", "  Configured Isdn Interface (dsl) 0",
    "   Channel State (0=Idle 1=Proposed 2=Busy 3=Reserved 4=Restart 5=Maint_Pend)",
    "    Channel :  1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4",
    "    State   :  3 3 3 3 3 3 3 3 3 3 3 3 3 3 3 3 3 2 0 0 0 0 0 3",
    "   Service State (0=Inservice 1=Maint 2=Outofservice 8=MaintPend 9=OOSPend)",
    "    Channel :  1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4",
    "    State   :  2 2 2 2 2 2 2 2 2 2 2 2 2 2 2 2 2 0 0 0 0 0 0 2"])

# 3200 is on a trunk call on timeslot 18; 3201 is on-hook
ACTIVE_CALLS = "\r\n".join([
    "11A2 : 233 3418430ms.1 +2180 pid:1 Answer 3200 active",
    " dur 00:01:15 tx:3750/600000 rx:3748/599680",
    " Tele 0/0/0 (233) [0/0/0] tx:75000/75000/0ms g711ulaw noise:-60 acom:20  i/0:-40/-41 dBm", "",
    "11A2 : 234 3418440ms.1 +2170 pid:900 Originate 5551234 active",
    " dur 00:01:15 tx:3748/599680 rx:3750/600000",
    " Tele 0/3/0:23 (234) [0/3/0.18] tx:75000/75000/0ms g711ulaw noise:-60 acom:20  i/0:-40/-41 dBm", "",
    "Telephony call-legs: 2", "SIP call-legs: 0", "Total call-legs: 2"])


def _history():
    """Two finished calls, two legs each, the way 15.0 prints them."""
    out = []
    for n, (caller, called, dur) in enumerate((("3230", "3200", "00:02:10"), ("3201", "5550100", "00:00:42"))):
        guid = f"0x5A0{n}C1D2 0x11E{n}4444 0x80{n}1AABB 0xCCDDEEF{n}"
        for origin, cid in ((2, 100 + 2 * n), (1, 101 + 2 * n)):
            out += ["GENERIC:", f"SetupTime=14:0{n}:01.120 CST Sat Sep 12 2026",
                    "Index=1", f"PeerAddress={caller if origin == 2 else called}", "PeerSubAddress=",
                    "PeerId=1", "PeerIfIndex=80", "LogicalIfIndex=0", "DisconnectCause=10  ",
                    "DisconnectText=normal call clearing (16)",
                    f"ConnectTime=14:0{n}:05.220 CST Sat Sep 12 2026",
                    f"DisconnectTime=14:0{n + 3}:15.220 CST Sat Sep 12 2026",
                    f"CallDuration={dur} sec", f"CallOrigin={origin}", "InfoType=speech", "TELE:",
                    f"ConnectionId[{guid}]" if origin == 2 else f"ConnectionId[{guid[:-1]}9]", f"IncomingConnectionId[{guid}]", f"CallID={cid}",
                    "Port=0/0/0 (100)", f"OriginalCallingNumber={caller}",
                    f"OriginalCalledNumber={called}", f"TranslatedCallingNumber={caller}",
                    f"TranslatedCalledNumber={called}", ""]
    return "\r\n".join(out)


def voice_show(base):
    """Phone-side show commands (BELL-VG only) -> text or None."""
    if base == "show voice port summary":
        return "\r\n".join([
            "                                           IN       OUT",
            "PORT            CH   SIG-TYPE   ADMIN OPER STATUS   STATUS   EC",
            "=============== == ============ ===== ==== ======== ======== ==",
            "0/0/0           --  fxs-ls      up    up   off-hook idle     y",
            "0/0/1           --  fxs-ls      up    dorm on-hook  idle     y",
            "0/3/0:23        18  xcc-voice   up    up   none     none     y"])
    if base == "show isdn status":
        return "\r\n".join([
            "Global ISDN Switchtype = primary-ni", "ISDN Serial0/3/0:23 interface",
            "    Layer 1 Status:", "\tACTIVE", "    Layer 2 Status:",
            "\tTEI = 0, Ces = 1, SAPI = 0, State = MULTIPLE_FRAME_ESTABLISHED"])
    if base == "show interfaces serial 0/3/0:23":
        return "\r\n".join([
            f"  Last input 00:00:{int(time.time() % 30):02d}, output never, output hang never",
            "     3247 packets input, 12987 bytes, 0 no buffer",
            "     3251 packets output, 12999 bytes, 0 underruns"])
    if base == "show voice call summary":
        return "\r\n".join([
            "PORT           CODEC     VAD VTSP STATE            VPM STATE",
            "============== ========= === ==================== ======================",
            "0/0/0          g711ulaw    n S_CONNECT             FXSLS_CONNECT",
            "0/0/1          -          -  -                     FXSLS_ONHOOK",
            "0/3/0:23.18    g711ulaw    n S_CONNECT             S_TSP_CONNECT"])
    if base == "show call active voice brief":
        return ACTIVE_CALLS
    if base.startswith("show call history voice"):
        return _history()
    if base == "show isdn service":
        return ISDN
    if base == "show sip-ua status registrar":
        return "\r\n".join([
            "Line          destination      expires(sec)  contact",
            "============  ===============  ============  ===============",
            "3230          172.20.10.51     3210          172.20.10.51"])
    if base == "show sip-ua register status":
        return "Line                             peer       expires(sec) reg survival P-Associ-URI"
    if base == "show ephone":
        return ("ephone-1[0] Mac:00AA.BBCC.3240 TCP socket:[1] activeLine:0 REGISTERED in SCCP ver 8/5\r\n"
                "mediaActive:0 whisper_mediaActive:0 startMedia:0 offhook:0 ringing:0 reset:0\r\n"
                "IP:172.20.10.53 51234 7960  keepalive 120 max_line 6\r\n"
                "button 1: dn 1  number 3240 CH1   IDLE")
    if base.startswith("show dialplan number "):
        num = base.split()[3]
        return f"Macro Exp.: {num}\r\n\r\nNo match, result=-1"
    if base == "dir /recursive flash:":
        return ("Directory of flash:/\r\n\r\n"
                "    1  -rw-    64321987  Jan 3 2024 10:00:00 +00:00  c2900-ipvoicek9.bin\r\n"
                "    2  -rw-        8000  Jan 3 2024 10:00:00 +00:00  welcome.au\r\n\r\n"
                "256487424 bytes total (102400000 bytes free)")
    if base == "dir flash:":
        return "256487424 bytes total (102400000 bytes free)"
    if base.startswith("show voice dsp group all"):
        return "DSP groups on slot 0:\r\n"
    if base == "show inventory":
        return 'NAME: "CISCO2911/K9 chassis", DESCR: "CISCO2911/K9 chassis"\r\nPID: CISCO2911/K9 , VID: V05 , SN: FAKE0001\r\n'
    if base == "show dhcp lease":
        return ""
    return None


# Switch ports the way a Catalyst shows them: (port state, vlan, PoE watts)
SWITCH_PORTS = {
    "CORE-SW": {"1/0/1": ("connected", "trunk", 0), "1/0/2": ("connected", "trunk", 0),
                "1/0/3": ("notconnect", "20", 0), "1/0/4": ("err-disabled", "30", 0),
                "1/0/5": ("connected", "10", 6.3), "1/0/6": ("connected", "10", 12.9)},
    "BENCH-SW": {"1/0/1": ("connected", "trunk", 0)},
    "OFFICE-SW": {"1/0/1": ("connected", "trunk", 0)},
}


def switch_show(dev, base):
    """Switch-only show commands -> text or None."""
    ports = SWITCH_PORTS.get(dev)
    if ports is None:
        return None
    names = {i[0].replace("GigabitEthernet", ""): i[3] for i in DEV[dev][1]}
    if base == "show interface status":
        return "\r\n".join(
            ["", "Port      Name               Status       Vlan       Duplex  Speed Type"] +
            [f"{'Gi' + p:<10}{names.get(p, '')[:18]:<19}{st:<13}{vlan:<11}{'a-full':<7}{'a-1000':>6} 10/100/1000BaseTX"
             for p, (st, vlan, _) in ports.items()])
    if base == "show power inline":
        return "\r\n".join(
            ["Interface Admin  Oper       Power   Device              Class Max",
             "--------- ------ ---------- ------- ------------------- ----- ----"] +
            [f"{'Gi' + p:<10}auto   {'on' if w else 'off':<11}{w:<8.1f}{'IP Phone' if w else 'n/a':<20}{'2' if w else 'n/a':<6}30.0"
             for p, (_, _, w) in ports.items()])
    if base == "show vlan brief":
        ids = sorted(int(i[0][4:]) for i in DEV[dev][1] if i[0].startswith("Vlan"))
        return "\r\n".join(
            ["", "VLAN Name                             Status    Ports",
             "---- -------------------------------- --------- -------------------------------"] +
            [f"{v:<5}{'LAB-' + str(v):<33}active    " for v in ids])
    if base == "show interfaces trunk":
        trunks = [p for p, (_, vlan, _) in ports.items() if vlan == "trunk"]
        return "\r\n".join(["", "Port        Vlans allowed on trunk"] +
                            [f"{'Gi' + p:<12}10,20,30" for p in trunks] + [""])
    return None


def respond(dev, cmd, down, st=None):
    st = st if st is not None else {"mode": "exec"}
    cmd = cmd.strip()
    if cmd == "end":
        st["mode"] = "exec"
        return ""
    if not cmd or cmd.startswith("terminal "):
        return ""
    if st["mode"] != "exec":
        if cmd.startswith("do "):              # exec command from config mode
            return respond(dev, cmd[3:], down, {"mode": "exec"})
        if cmd.split()[0] in ("show", "write"):
            return "                ^\r\n% Invalid input detected at '^' marker."
        return config_line(dev, st, cmd)
    if cmd in ("configure terminal", "conf t"):
        st["mode"] = "config"
        return "Enter configuration commands, one per line.  End with CNTL/Z."
    base, _, filt = cmd.partition(" | include ")
    base = base.strip()
    voice = voice_show(base) if dev == "BELL-VG" else switch_show(dev, base)
    if voice is not None:
        text = voice
    elif base == "show users":
        text = ("    Line       User       Host(s)              Idle       Location\r\n"
                "*  2 vty 0     admin      idle                 00:00:00 127.0.0.1\r\n\r\n"
                "  Interface    User               Mode         Idle     Peer Address")
    elif base == "show fake-applied":           # not IOS: what has been typed in config mode
        text = "\r\n".join(APPLIED[dev])
    elif base == "show interfaces":
        text = show_interfaces(dev, down)
    elif base == "show ip interface brief":
        text = show_ip_int_brief(dev)
    elif base == "show cdp neighbors detail":
        text = neighbors(dev, "cdp")
    elif base == "show lldp neighbors detail":
        text = neighbors(dev, "lldp")
    elif base == "show running-config":
        text = "Building configuration...\r\n\r\n" + running_config(dev)
    elif base == "show version":
        text = ("Cisco IOS XE Software, Version 16.09.04\r\n"
                "Cisco IOS Software [Fuji], ISR Software (X86_64_LINUX_IOSD-UNIVERSALK9-M), Version 16.9.4\r\n"
                f"{dev} uptime is 3 weeks, 2 days, 4 hours, 12 minutes\r\n")
    else:
        return "                ^\r\n% Invalid input detected at '^' marker."
    if filt:
        rx = re.compile(filt)
        text = "\r\n".join(l for l in text.split("\r\n") if rx.search(l))
    return text


def serve(dev, port, down):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(8)
    while True:
        c, _ = srv.accept()
        if dev in down:
            c.close()          # "unreachable"
            continue
        threading.Thread(target=session, args=(c, dev, down), daemon=True).start()


AUTH = None     # (user, password, prompt symbol) when --auth is given
MOTD = ""


def session(c, dev, down):
    """One vty. With AUTH set it asks Username:/Password: first (asking
    again after "% Login invalid"), then prints MOTD, like a real IOS line."""
    buf = b""
    state = "user" if AUTH else "cli"
    typed_user, sym = "", "#"
    st = {"mode": "exec"}          # exec / config / ("block", header)
    try:
        if AUTH:
            c.sendall(b"\r\n\r\nUser Access Verification\r\n\r\nUsername: ")
        else:
            c.sendall(f"\r\n{dev}#".encode())       # IOS speaks first
        while True:
            data = c.recv(4096)
            if not data:
                return
            buf += data
            while b"\r" in buf:
                line, buf = buf.split(b"\r", 1)
                cmd = line.replace(b"\x15", b"").replace(b"\n", b"").decode()
                if state == "user":
                    if not cmd:                  # IOS just asks again
                        c.sendall(b"\r\nUsername: ")
                        continue
                    typed_user, state = cmd, "pw"
                    c.sendall((cmd + "\r\nPassword: ").encode())
                    continue
                if state == "pw":
                    if (typed_user, cmd) == AUTH[:2]:
                        state, sym = "cli", AUTH[2]
                        c.sendall(("\r\n" + (MOTD + "\r\n" if MOTD else "") + f"{dev}{sym}").encode())
                    else:
                        state = "user"
                        c.sendall(b"\r\n% Login invalid\r\n\r\nUsername: ")
                    continue
                out = respond(dev, cmd, down, st)
                mode = st["mode"]
                where = ("" if mode == "exec" else "(config)" if mode == "config" else
                         "(config-if)" if mode[1].startswith("interface") else "(config-sub)")
                c.sendall((cmd + "\r\n" + (out + "\r\n" if out else "")
                           + f"{dev}{where}{sym}").encode())
    except OSError:
        return


# ---- SNMP agent: read-only v2c, like "snmp-server community X RO" ----
SNMP_COMMUNITY = None
SNMP_MAX = 1400          # bytes per response (IOS default packetsize is 1500)
ERRDISABLED = {("CORE-SW", "GigabitEthernet1/0/4")}   # seen only over SNMP


def snmp_mib(dev):
    """Sorted [(oid tuple, encoded value)] describing the device right now."""
    import router.snmp as S
    now = time.time()
    rows = []
    add = lambda oid, val: rows.append((S.as_oid(oid), val))
    octets = lambda s: S.tlv(S.OCTET_STRING, s.encode())
    add("1.3.6.1.2.1.1.1.0", octets("Cisco IOS Software, ISR Software, Version 16.9.4"))
    add("1.3.6.1.2.1.1.3.0", S.enc_uint(int((now - T0) * 100) + 181_872_000, S.TIMETICKS))
    add("1.3.6.1.2.1.1.5.0", octets(f"{dev}.lab.example"))
    add("1.3.6.1.2.1.1.6.0", octets("Test lab"))
    for idx, (n, ip, mask, desc, bw) in enumerate(DEV[dev][1], start=1):
        unused = not desc and not ip and n.startswith("GigabitEthernet1/0/")
        iftype = 24 if n.startswith("Loopback") else 53 if n.startswith("Vlan") \
            else 135 if "." in n else 6
        ib, ob = counters(dev, n, now) if not unused else (0, 0)
        errs = int((now - T0) / 20) if (dev, n) == ("BARN-RT", "GigabitEthernet0/1") else 0
        t = "1.3.6.1.2.1.2.2.1."
        add(t + f"2.{idx}", octets(n))
        add(t + f"3.{idx}", S.enc_int(iftype))
        add(t + f"7.{idx}", S.enc_int(1))
        add(t + f"8.{idx}", S.enc_int(2 if unused else 1))
        add(t + f"10.{idx}", S.enc_uint(ib % 2**32, S.COUNTER32))
        di, do = drops(dev, n, now)
        add(t + f"13.{idx}", S.enc_uint(di, S.COUNTER32))
        add(t + f"14.{idx}", S.enc_uint(errs, S.COUNTER32))
        add(t + f"16.{idx}", S.enc_uint(ob % 2**32, S.COUNTER32))
        add(t + f"19.{idx}", S.enc_uint(do, S.COUNTER32))
        add(t + f"20.{idx}", S.enc_uint(0, S.COUNTER32))
        x = "1.3.6.1.2.1.31.1.1.1."
        add(x + f"1.{idx}", octets(re.sub(r"^GigabitEthernet", "Gi", n)))
        add(x + f"6.{idx}", S.enc_uint(ib, S.COUNTER64))
        add(x + f"10.{idx}", S.enc_uint(ob, S.COUNTER64))
        add(x + f"15.{idx}", S.enc_uint(bw // 1000, S.GAUGE32))
        add(x + f"18.{idx}", octets(desc))
        if ip:
            add(f"1.3.6.1.2.1.4.20.1.2.{ip}", S.enc_int(idx))
            add(f"1.3.6.1.2.1.4.20.1.3.{ip}", S.tlv(S.IPADDRESS, socket.inet_aton(mask)))
        if (dev, n) in ERRDISABLED:
            add(f"1.3.6.1.4.1.9.9.548.1.3.1.1.2.{idx}.0", S.enc_int(22))   # bpduGuard
    rows.sort()
    return rows


def snmp_serve(dev, port, down):
    import bisect
    import router.snmp as S
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", port))
    while True:
        data, addr = sock.recvfrom(65535)
        if dev in down:
            continue
        try:
            msg = S.decode_message(data)
        except Exception:
            continue
        if msg["community"] != SNMP_COMMUNITY.encode():
            continue                       # IOS says nothing to a wrong community
        mib = snmp_mib(dev)
        oids = [o for o, _ in mib]

        def exact(o):
            i = bisect.bisect_left(oids, o)
            return mib[i][1] if i < len(oids) and oids[i] == o else S.tlv(S.NO_SUCH_INSTANCE, b"")

        def after(o):
            i = bisect.bisect_right(oids, o)
            return mib[i] if i < len(oids) else (o, S.tlv(S.END_OF_MIB_VIEW, b""))
        req = [o for o, _, _ in msg["varbinds"]]
        if msg["type"] == S.GET:
            vbs = [(o, exact(o)) for o in req]
        elif msg["type"] == S.GETNEXT:
            vbs = [after(o) for o in req]
        elif msg["type"] == S.GETBULK:
            nr, mr = msg["error_status"], msg["error_index"]   # same slots in a bulk PDU
            vbs = [after(o) for o in req[:nr]]
            cur = req[nr:]
            for _ in range(mr):
                row = [after(o) for o in cur]
                vbs += row
                cur = [o for o, _ in row]
        else:
            continue
        body, size = [], 60
        for o, val in vbs:                 # cut the response to fit, like IOS
            vb = S.tlv(S.SEQUENCE, S.enc_oid(o) + val)
            if size + len(vb) > SNMP_MAX and body:
                break
            body.append(vb)
            size += len(vb)
        pdu = S.tlv(S.RESPONSE, S.enc_int(msg["request_id"]) + S.enc_int(0) + S.enc_int(0)
                    + S.tlv(S.SEQUENCE, b"".join(body)))
        sock.sendto(S.tlv(S.SEQUENCE, S.enc_int(1) + S.tlv(S.OCTET_STRING, msg["community"])
                          + pdu), addr)


if __name__ == "__main__":
    import argparse
    import os
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    ap = argparse.ArgumentParser(description="fake home and club IOS network")
    ap.add_argument("baseport", type=int)
    ap.add_argument("--down", nargs="*", default=[], help="devices that refuse connections")
    ap.add_argument("--auth", help="require a vty login: user:password[:>] (> = user mode)")
    ap.add_argument("--motd", default="", help="banner printed after login")
    ap.add_argument("--snmp", metavar="COMMUNITY",
                    help="also answer SNMPv2c on UDP BASEPORT+100+n with this community")
    args = ap.parse_args()
    if args.auth:
        u, p, *rest = args.auth.split(":")
        AUTH = (u, p, rest[0] if rest else "#")
    MOTD = args.motd
    SNMP_COMMUNITY = args.snmp
    base, down = args.baseport, set(args.down)
    devs = []
    for i, name in enumerate(DEV):
        threading.Thread(target=serve, args=(name, base + i, down), daemon=True).start()
        d = {"id": name.lower(), "name": name, "role": DEV[name][0],
             "transport": "telnet", "telnet": {"host": "127.0.0.1", "port": base + i},
             "serial": {"port": "/dev/null", "baud": 9600},
             "enable_password": "", "login_password": "", "login_username": ""}
        if SNMP_COMMUNITY:
            threading.Thread(target=snmp_serve, args=(name, base + 100 + i, down),
                             daemon=True).start()
            d.update(snmp_community=SNMP_COMMUNITY,
                     snmp={"host": "127.0.0.1", "port": base + 100 + i})
        devs.append(d)
    print(json.dumps(devs), flush=True)
    while True:
        time.sleep(3600)
