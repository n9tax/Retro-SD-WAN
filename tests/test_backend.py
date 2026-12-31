"""Offline tests for Retro SD-WAN backend: traffic parsing/rates, LLDP
parsing, map building (dedupe, segments, clouds). Canned IOS output only."""
import os
import time
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox   # noqa: E402,F401  (keeps the real config and data out of it)

from router import traffic as T
from router import netmap as N
from router.parser import parse_running_config

SHOW_INT_FULL = """\
GigabitEthernet0/0 is up, line protocol is up \r
  Hardware is MV96340 Ethernet, address is 0019.aa1b.2c3d (bia 0019.aa1b.2c3d)
  Description: bell room to office
  Internet address is 172.30.0.1/30
  MTU 1500 bytes, BW 100000 Kbit/sec, DLY 100 usec,
     reliability 255/255, txload 1/255, rxload 1/255
  Full-duplex, 100Mb/s, media type is RJ45
  Input queue: 0/75/3/0 (size/max/drops/flushes); Total output drops: 7
  5 minute input rate 2000 bits/sec, 3 packets/sec
  5 minute output rate 1000 bits/sec, 2 packets/sec
     123456 packets input, 1000000 bytes, 0 no buffer
     0 input errors, 0 CRC, 0 frame, 0 overrun, 0 ignored
     234567 packets output, 2000000 bytes, 0 underruns
     4 output errors, 0 collisions, 1 interface resets
GigabitEthernet0/1 is administratively down, line protocol is down
  MTU 1500 bytes, BW 1000000 Kbit/sec, DLY 10 usec,
  5 minute input rate 0 bits/sec, 0 packets/sec
  5 minute output rate 0 bits/sec, 0 packets/sec
     0 packets input, 0 bytes, 0 no buffer
     0 input errors, 0 CRC, 0 frame, 0 overrun, 0 ignored
     0 packets output, 0 bytes, 0 underruns
     0 output errors, 0 collisions, 0 interface resets
GigabitEthernet1/0/5 is down, line protocol is down (err-disabled)
  30 second input rate 0 bits/sec, 0 packets/sec
     0 packets input, 0 bytes, 0 no buffer
GigabitEthernet1/0/6 is up, line protocol is up (connected)
  Description: to BELL-VG
  MTU 1500 bytes, BW 1000000 Kbit/sec, DLY 10 usec,
  Full-duplex, 1000Mb/s, media type is 10/100/1000BaseTX
  30 second input rate 5000000 bits/sec, 500 packets/sec
  30 second output rate 2500000 bits/sec, 250 packets/sec
     10 packets input, 5000 bytes, 0 no buffer
     20 packets output, 9000 bytes, 0 underruns
Vlan10 is up, line protocol is up
  Internet address is 172.20.10.2/24
  5 minute input rate 900 bits/sec, 1 packets/sec
     5 packets input, 800 bytes, 0 no buffer
     5 packets output, 800 bytes, 0 underruns
"""


def test_traffic():
    ifs = T.parse_show_interfaces(SHOW_INT_FULL)
    names = [i["name"] for i in ifs]
    assert names == ["GigabitEthernet0/0", "GigabitEthernet0/1",
                     "GigabitEthernet1/0/5", "GigabitEthernet1/0/6",
                     "Vlan10"], names
    g0 = ifs[0]
    assert g0["description"] == "bell room to office"
    assert g0["ip"] == "172.30.0.1/30"
    assert g0["bw_kbps"] == 100000
    assert (g0["duplex"], g0["speed"]) == ("full", "100Mb/s")
    assert (g0["in_bytes"], g0["out_bytes"]) == (1000000, 2000000)
    assert (g0["in_errors"], g0["out_errors"]) == (0, 4)
    assert (g0["in_drops"], g0["out_drops"]) == (3, 7)
    assert (g0["avg_in_bps"], g0["avg_out_bps"], g0["avg_window"]) == (2000, 1000, "5m")
    assert ifs[3]["avg_window"] == "30s" and ifs[3]["reason"] == "connected"

    tr = T.TrafficTracker()
    r1 = tr.ingest("d", T.parse_show_interfaces(SHOW_INT_FULL), now=1000.0)
    by = {i["name"]: i for i in r1["interfaces"]}
    assert by["GigabitEthernet0/0"]["rate_src"] == "avg"
    assert by["GigabitEthernet0/0"]["in_bps"] == 2000
    assert [by[n]["state"] for n in names] == ["up", "admin", "err", "up", "up"]
    assert by["Vlan10"]["logical"] and not by["GigabitEthernet0/0"]["logical"]
    # utilisation vs BW: 5 Mb/s on a 1 Gb/s port
    assert by["GigabitEthernet1/0/6"]["util_in"] == 0.005

    # second poll 10 s later: +1,250,000 bytes in = 1 Mb/s; 2 new out errors
    text2 = (SHOW_INT_FULL
             .replace("123456 packets input, 1000000 bytes",
                      "123999 packets input, 2250000 bytes")
             .replace("4 output errors", "6 output errors")
             .replace("Input queue: 0/75/3/0", "Input queue: 0/75/23/0"))
    r2 = tr.ingest("d", T.parse_show_interfaces(text2), now=1010.0)
    g = {i["name"]: i for i in r2["interfaces"]}["GigabitEthernet0/0"]
    assert g["rate_src"] == "live", g
    assert g["in_bps"] == 1_000_000, g["in_bps"]
    assert g["out_bps"] == 0
    assert g["out_errors_delta"] == 2
    assert r2["totals"]["err_ifaces"] == ["GigabitEthernet0/0"]
    # dropped packets: 20 more input drops in 10 s = 2/s, none out
    assert (g["in_drops_delta"], g["out_drops_delta"]) == (20, 0), g
    assert (g["in_dps"], g["out_dps"]) == (2.0, 0.0), g
    assert r2["totals"]["in_dps"] == 2.0 and r2["totals"]["drop_ifaces"] == ["GigabitEthernet0/0"]
    al = T.alerts_for(r2["interfaces"])
    assert any(a["kind"] == "drops" and a["if"] == "GigabitEthernet0/0" for a in al), al
    assert T.compact(g)["di"] == 2.0
    # below DROP_ALERT_PPS: charted but no alert
    quiet = dict(g, in_dps=0.4, out_dps=0.2)
    assert not [a for a in T.alerts_for([quiet]) if a["kind"] == "drops"]
    # physical totals exclude Vlan10
    assert r2["totals"]["phys_count"] == 4 and r2["totals"]["count"] == 5

    # counter reset (clear counters) -> falls back to avg, no negative rate
    text3 = SHOW_INT_FULL.replace("123456 packets input, 1000000 bytes",
                                  "1 packets input, 64 bytes")
    r3 = tr.ingest("d", T.parse_show_interfaces(text3), now=1020.0)
    g = {i["name"]: i for i in r3["interfaces"]}["GigabitEthernet0/0"]
    assert g["rate_src"] == "avg" and g["in_bps"] == 2000
    # the drop counter went backwards too: no reading rather than a negative one
    assert g["in_dps"] is None and g["in_drops_delta"] == 0, g

    h = tr.history("d")
    assert len(h["GigabitEthernet0/0"]) == 3
    assert list(h["GigabitEthernet0/0"][1][3:]) == [2.0, 0], h["GigabitEthernet0/0"][1]
    assert len(tr.history("d", since=1005.0)["GigabitEthernet0/0"]) == 2
    assert tr.cached("d", max_age=1e12) is r3
    print("traffic OK")


LLDP = """\
Capability codes:
    (R) Router, (B) Bridge, (T) Telephone, (C) DOCSIS Cable Device
------------------------------------------------
Local Intf: Gi0/2
Chassis id: 0418.d6aa.bbcc
Port id: eth0
Port Description: data
System Name: ROOF-RADIO

System Description:
Acme PTP 500 point-to-point radio

Time remaining: 101 seconds
System Capabilities: B,W
Enabled Capabilities: B
Management Addresses:
    IP: 172.30.9.5
Auto Negotiation - supported, enabled
------------------------------------------------
Local Intf: Gi0/0
Chassis id: 0019.aa1b.0000
Port id: Gi0/0
System Name: OFFICE-RT.lab.example

Enabled Capabilities: R
Management Addresses:
    IP: 172.30.0.2
------------------------------------------------

Total entries displayed: 2
"""

CDP = """\
-------------------------
Device ID: OFFICE-RT.lab.example
Entry address(es):
  IP address: 172.30.0.2
Platform: cisco ISR4331/K9,  Capabilities: Router Switch IGMP
Interface: GigabitEthernet0/0,  Port ID (outgoing port): GigabitEthernet0/0/0
"""


def test_neighbors():
    l = N.parse_lldp_detail(LLDP)
    assert [x["device_id"] for x in l] == ["ROOF-RADIO", "OFFICE-RT.lab.example"]
    assert l[0]["ip"] == "172.30.9.5" and l[0]["caps"] == "Bridge"
    assert l[0]["platform"].startswith("Acme")
    assert N.classify(l[0]["platform"], l[0]["caps"]) == "switch"
    # a phone passes its PC port through, but it's a phone, not a switch
    assert N.classify("Cisco IP Phone SPA504G", "Host Phone Two-port Mac Relay") == "phone"
    assert N.classify("Polycom VVX 600", "Bridge Telephone") == "phone"
    assert N.parse_lldp_detail("% LLDP is not enabled") == []
    c = N.parse_cdp_detail(CDP)
    assert c[0]["ip"] == "172.30.0.2" and c[0]["proto"] == "cdp"
    assert N.short_name("SW1.lab.example(FOC1234)") == "SW1"
    print("neighbors OK")


def iface(name, ip=None, mask=None, dhcp=False):
    return {"name": name, "ip": ip, "mask": mask, "dhcp": dhcp,
            "live_ip": ip, "oper": "up", "description": None}


def test_build_map():
    bell = {"id": "bellvg", "name": "bell", "role": "router", "online": True,
           "hostname": "BELL-VG",
           "interfaces": [iface("GigabitEthernet0/0", "172.30.0.1", "255.255.255.252"),
                          iface("GigabitEthernet0/1", "172.20.10.1", "255.255.255.0"),
                          iface("GigabitEthernet0/2", "172.30.9.1", "255.255.255.0"),
                          iface("GigabitEthernet0/3", dhcp=True),
                          iface("Loopback0", "172.31.255.1", "255.255.255.255")],
           "neighbors": (N.parse_cdp_detail(CDP) + N.parse_lldp_detail(LLDP)),
           "defaults": ["203.0.113.1"]}
    office = {"id": "officert", "name": "office", "role": "router", "online": True,
           "hostname": "OFFICE-RT",
           "interfaces": [iface("GigabitEthernet0/0/0", "172.30.0.2", "255.255.255.252"),
                          iface("GigabitEthernet0/0/1", "172.20.10.3", "255.255.255.0")],
           "neighbors": [{"proto": "cdp", "device_id": "BELL-VG.lab.example",
                          "ip": "172.30.0.1", "platform": "cisco", "caps": "Router",
                          "local_if": "GigabitEthernet0/0/0",
                          "remote_if": "GigabitEthernet0/0"}],
           "defaults": ["172.30.0.1"]}
    sw = {"id": "coresw", "name": "coresw", "role": "switch", "online": False,
          "stale": True, "error": "timed out", "hostname": "CORE-SW",
          "interfaces": [iface("Vlan10", "172.20.10.2", "255.255.255.0")],
          "neighbors": [], "defaults": []}
    g = N.build_map([bell, office, sw])
    nodes = {n["key"]: n for n in g["nodes"]}
    # BELL-VG<->OFFICE-RT seen by CDP from both ends and LLDP from one: ONE edge
    between = [e for e in g["edges"] if {e["a"], e["b"]} == {"bellvg", "officert"}]
    assert len(between) == 1, between
    e = between[0]
    assert "172.30.0.0/30" in e["labels"], e
    assert set(e["via"]) == {"cdp"}, e["via"]   # LLDP duplicate suppressed
    # the unmanaged point-to-point radio from LLDP, with the /24 on that port
    assert nodes["ROOF-RADIO"]["kind"] == "switch"
    mw = [e for e in g["edges"] if "ROOF-RADIO" in (e["a"], e["b"])]
    assert len(mw) == 1 and "172.30.9.0/24" in mw[0]["labels"], mw
    # 172.20.10.0/24 is on three devices -> one segment node with three spokes
    seg = nodes["net:172.20.10.0/24"]
    assert seg["kind"] == "lan"
    spokes = [e for e in g["edges"] if "net:172.20.10.0/24" in (e["a"], e["b"])]
    assert len(spokes) == 3 and all(x["kind"] == "member" for x in spokes)
    # no pairwise clique edges for that subnet
    assert not any("172.20.10.0/24" in x["labels"] for x in g["edges"])
    # dhcp cloud + default route cloud; office's default points at bell -> no cloud
    assert "cloud:bellvg:GigabitEthernet0/3" in nodes
    assert "cloud:default:203.0.113.1" in nodes
    assert "cloud:default:172.30.0.1" not in nodes
    # stale device carried through
    assert nodes["coresw"]["stale"] and not nodes["coresw"]["online"]
    # managed detail shows prefix lengths, loopback /32 kept as a detail
    assert "Gi0/0: 172.30.0.1/30" in nodes["bellvg"]["detail"]
    assert nodes["bellvg"]["hostname"] == "BELL-VG"
    print("build_map OK:", len(g["nodes"]), "nodes,", len(g["edges"]), "edges")


SWITCH_CFG = """\
hostname CORE-SW
!
interface GigabitEthernet1/0/1
 description uplink
 switchport mode trunk
!
interface Vlan10
 ip address 172.20.10.2 255.255.255.0
!
interface Vlan20
 ip address dhcp
!
ip default-gateway 172.20.10.1
"""


def test_switch_parse():
    p = parse_running_config(SWITCH_CFG)
    assert p["hostname"] == "CORE-SW"
    v = {i["name"]: i for i in p["interfaces"]}
    assert v["Vlan10"]["ip"] == {"address": "172.20.10.2", "mask": "255.255.255.0"}, v["Vlan10"]["ip"]
    assert v["Vlan20"]["ip"]["address"] == "dhcp"
    import re
    import app  # noqa: the regexes live there
    assert app._GATEWAY_RE.findall(SWITCH_CFG) == ["172.20.10.1"]
    m = app._DEFAULT_RE.search("ip route 0.0.0.0 0.0.0.0 GigabitEthernet0/1 10.9.9.9 name x")
    assert (m.group(1), m.group(2)) == ("GigabitEthernet0/1", "10.9.9.9")
    print("switch parse OK")


test_traffic()
test_neighbors()
test_build_map()
test_switch_parse()


def test_fold_shared_ports():
    cdp = lambda lif, dev, rif: {"proto": "cdp", "device_id": dev, "ip": None,
                                 "platform": "cisco GRWIC-D-ES-2S-8PC", "caps": "Switch IGMP",
                                 "local_if": lif, "remote_if": rif}
    r = {"id": "r", "name": "r", "role": "router", "online": True, "hostname": "SHED-RT",
         "interfaces": [iface("GigabitEthernet0/2/0", "192.168.25.5", "255.255.255.252")],
         "neighbors": [cdp("GigabitEthernet0/2/0", "SHED-RT-SW.lab", f"FastEthernet0/{p}")
                       for p in (15, 9, 16, 14, 13, 12, 11, 10)]
                    + [cdp("GigabitEthernet0/0/0", "PEER", "GigabitEthernet0/1"),
                       cdp("GigabitEthernet0/0/1", "PEER", "GigabitEthernet0/2")],
         "defaults": []}
    g = N.build_map([r])
    sw = [e for e in g["edges"] if "SHED-RT-SW" in (e["a"], e["b"])]
    assert len(sw) == 1, sw
    far = sw[0]["b_if"] if sw[0]["a"] == "r" else sw[0]["a_if"]
    assert far == "Fa0/9-16", far
    assert sw[0]["labels"] == ["192.168.25.4/30"], sw[0]["labels"]
    assert len([e for e in g["edges"] if "PEER" in (e["a"], e["b"])]) == 2   # real parallel cables
    assert N.compact_ports(["Gi1/0/1", "Gi1/0/2", "Gi1/0/4", "Te1/1/1"]) == "Gi1/0/1-2,Gi1/0/4,Te1/1/1"
    print("fold shared ports OK")


test_fold_shared_ports()


def test_fleet():
    import threading
    tr = T.TrafficTracker()
    calls, gate = [], threading.Event()
    def poll(dev, background=False):
        if background and dev == "clionly":
            raise T.Skip()
        calls.append(dev)
        if dev == "dead":
            raise RuntimeError("connect failed: timed out")
        if dev == "slow":
            gate.wait(5)
        tr.ingest(dev, T.parse_show_interfaces(SHOW_INT_FULL if dev != "quiet" else QUIET))
    f = T.Fleet(tr, poll)
    t0 = time.time()
    f.refresh(["a", "dead", "slow", "quiet"], max_age=0, wait=1)
    assert time.time() - t0 < 2.5, "a slow device held up the answer"
    snap = f.snapshot(["a", "dead", "slow", "quiet"], stale_after=90)
    assert snap["dead"]["health"] == "down" and "timed out" in snap["dead"]["error"]
    assert snap["slow"]["health"] == "polling" and snap["slow"]["polling"]
    assert snap["quiet"]["health"] == "ok", snap["quiet"]["alerts"]
    kinds = {a["kind"] for a in snap["a"]["alerts"]}
    assert "err" in kinds and snap["a"]["health"] == "bad", snap["a"]["alerts"]   # Gi1/0/5 err-disabled
    assert not any(a["if"] == "GigabitEthernet0/1" for a in snap["a"]["alerts"])  # admin down: fine
    # a second refresh while "slow" is still running must not start another poll
    f.refresh(["slow"], max_age=0, wait=0.1)
    assert calls.count("slow") == 1, calls
    gate.set()
    time.sleep(0.3)
    assert f.snapshot(["slow"], stale_after=90)["slow"]["health"] in ("ok", "bad")
    assert len(f.history()) == 1       # one aggregate sample per snapshot burst
    # a background poll the device declines (CLI-only) is not a failure
    f.refresh(["clionly"], max_age=0, wait=2, background=True)
    s = f.snapshot(["clionly"], stale_after=90)["clionly"]
    assert s["health"] == "unknown" and s["error"] is None, s
    f.refresh(["clionly"], max_age=0, wait=2)          # a dashboard poll does read it
    assert f.snapshot(["clionly"], stale_after=90)["clionly"]["health"] in ("ok", "bad")
    c = T.compact(tr.last("a")[1]["interfaces"][0])
    assert c["n"] == "GigabitEthernet0/0" and c["bw"] == 100000 and c["d"] == "bell room to office"
    print("fleet OK")


QUIET = """GigabitEthernet0/0 is up, line protocol is up
  Description: uplink
  MTU 1500 bytes, BW 1000000 Kbit/sec, DLY 10 usec,
  5 minute input rate 1000 bits/sec, 1 packets/sec
  5 minute output rate 1000 bits/sec, 1 packets/sec
     10 packets input, 1000 bytes, 0 no buffer
     0 input errors, 0 CRC, 0 frame, 0 overrun, 0 ignored
     10 packets output, 1000 bytes, 0 underruns
     0 output errors, 0 collisions, 0 interface resets
GigabitEthernet0/1 is down, line protocol is down (notconnect)
     0 packets input, 0 bytes, 0 no buffer
"""


test_fleet()

from router.security import generate_ssh_commands, has_ssh_keys          # noqa: E402
OFF = "SSH Disabled - version 1.99\n%Please create RSA keys to enable SSH (and of atleast 768 bits for SSH v2).\n"
WEB = "Key name: TP-self-signed-1234567890\nKey type: RSA KEYS\n Key Data:\n"      # the web page's, no use to SSH
assert not has_ssh_keys(OFF, WEB) and not has_ssh_keys(OFF, "") and not has_ssh_keys("% Invalid input", "")
assert not has_ssh_keys("SSH Disabled - version 1.99\n%Please create RSA keys (of atleast 768 bits size) to enable SSH v2.", "")
assert has_ssh_keys("SSH Enabled - version 1.99\n", WEB) and has_ssh_keys("SSH Enabled - version 2.0\n", "")
assert any(c.startswith("crypto key generate") for c in generate_ssh_commands("example.net", have_keys=has_ssh_keys(OFF, WEB)))
print("ALL PASS")
