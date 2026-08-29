"""Parse a Cisco IOS running-config into a structured model.

IOS configs are block-structured by indentation: a top-level line at column 0
opens a block, indented lines below it are its children.
"""
import re


def _blocks(text):
    """Yield (header, [child lines]) for every top-level config block."""
    header, children = None, []
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.strip() == "!":
            continue
        if line.startswith(" "):
            if header is not None:
                children.append(line.strip())
        else:
            if header is not None:
                yield header, children
            header, children = line.strip(), []
    if header is not None:
        yield header, children


def parse_timeslots(spec):
    """'1-12,24' -> sorted list of ints."""
    slots = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            slots.update(range(int(a), int(b) + 1))
        else:
            slots.add(int(part))
    return sorted(slots)


def format_timeslots(slots):
    """[1,2,3,24] -> '1-3,24'."""
    slots = sorted(set(slots))
    parts, i = [], 0
    while i < len(slots):
        j = i
        while j + 1 < len(slots) and slots[j + 1] == slots[j] + 1:
            j += 1
        parts.append(str(slots[i]) if i == j else f"{slots[i]}-{slots[j]}")
        i = j + 1
    return ",".join(parts)


def parse_running_config(text):
    model = {
        "hostname": None,
        "isdn_switch_type": None,
        "controllers": [],
        "dial_peers": [],
        "voice_ports": [],
        "interfaces": [],
        "trunk_groups": [],
        "ospf": [],
        "static_routes": [],
        "eigrp": [],
        "rip": None,
        "bgp": None,
        "dns": {"server": False, "lookup": True, "domain": None,
                "name_servers": [], "hosts": [], "primary_zones": [],
                "source_interface": None},
        "voice_register_global": None,
        "voice_register_dns": [],
        "voice_register_pools": [],
        "ephones": [],
        "ephone_dns": [],
        "telephony_service": None,
        "tftp_server_files": [],
        "raw": text,
    }

    # DNS is all single lines too (IOS spells the domain command both
    # "ip domain name X" and the older "ip domain-name X")
    dns = model["dns"]
    for line in text.splitlines():
        s = line.strip()
        if s == "ip dns server":
            dns["server"] = True
        elif s == "no ip domain lookup" or s == "no ip domain-lookup":
            dns["lookup"] = False
        elif s.startswith(("ip domain name ", "ip domain-name ")):
            dns["domain"] = s.split()[-1]
        elif s.startswith("ip name-server "):
            dns["name_servers"] += s.split()[2:]
        elif s.startswith(("ip domain lookup source-interface ",
                           "ip domain-lookup source-interface ")):
            dns["source_interface"] = s.split()[-1]
        elif s.startswith("ip host ") and " vrf " not in s:
            # ip host NAME [tcp-port] A.B.C.D [A.B.C.D ...]
            parts = s.split()
            ips = [p for p in parts[3:]
                   if re.match(r"^\d+\.\d+\.\d+\.\d+$", p)]
            if len(parts) >= 4 and ips:
                dns["hosts"].append({"name": parts[2], "ips": ips, "raw": s})
        elif s.startswith("ip dns primary "):
            m = re.match(r"ip dns primary (\S+) soa (\S+) (\S+)", s)
            if m:
                dns["primary_zones"].append(
                    {"zone": m.group(1), "ns": m.group(2),
                     "mailbox": m.group(3), "raw": s})

    # static routes are single lines, not blocks — scan the raw text
    for line in text.splitlines():
        m = re.match(r"^ip route (?:vrf \S+ )?(\d+\.\d+\.\d+\.\d+) "
                     r"(\d+\.\d+\.\d+\.\d+) (\S+)(?:\s+(\S+))?(.*)$", line)
        if m:
            net, mask, nh1, nh2, rest = m.groups()
            # next hop can be "IP", "Iface", or "Iface IP"
            iface = nexthop = None
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", nh1):
                nexthop = nh1
                if nh2:              # tokens after the IP are distance/name
                    rest = " " + nh2 + rest
            else:
                iface = nh1
                if nh2 and re.match(r"^\d+\.\d+\.\d+\.\d+$", nh2):
                    nexthop = nh2
                elif nh2:
                    rest = " " + nh2 + rest
            dm = re.search(r"(?:^|\s)(\d{1,3})(?=\s|$)", rest or "")
            nm = re.search(r"name (\S+)", rest or "")
            model["static_routes"].append({
                "network": net, "mask": mask, "interface": iface,
                "next_hop": nexthop,
                "distance": int(dm.group(1)) if dm else None,
                "name": nm.group(1) if nm else None,
                "permanent": "permanent" in (rest or ""),
                "raw": line.strip()})

    for header, children in _blocks(text):
        if header.startswith("hostname "):
            model["hostname"] = header.split(None, 1)[1]

        elif header.startswith("isdn switch-type "):
            model["isdn_switch_type"] = header.split(None, 2)[2]

        elif header.startswith("trunk group "):
            model["trunk_groups"].append(header.split(None, 2)[2])

        elif header.startswith("controller T1 ") or header.startswith("controller E1 "):
            _, ctype, cid = header.split()
            ctrl = {
                "type": ctype, "id": cid, "framing": None, "linecode": None,
                "clock_source": None, "cablelength": None,
                "pri_group": None, "ds0_groups": [], "channel_groups": [],
                "shutdown": False, "raw_lines": children,
            }
            for c in children:
                if c.startswith("framing "):
                    ctrl["framing"] = c.split(None, 1)[1]
                elif c.startswith("linecode "):
                    ctrl["linecode"] = c.split(None, 1)[1]
                elif c.startswith("clock source "):
                    ctrl["clock_source"] = c.split(None, 2)[2]
                elif c.startswith("cablelength "):
                    ctrl["cablelength"] = c.split(None, 1)[1]
                elif c == "shutdown":
                    ctrl["shutdown"] = True
                elif c.startswith("pri-group timeslots "):
                    m = re.match(r"pri-group timeslots (\S+)(?: nfas.*)?", c)
                    if m:
                        ctrl["pri_group"] = {
                            "timeslots": m.group(1),
                            "slots": parse_timeslots(m.group(1)),
                        }
                elif c.startswith("ds0-group "):
                    m = re.match(r"ds0-group (\d+) timeslots (\S+) type (.+)", c)
                    if m:
                        ctrl["ds0_groups"].append({
                            "id": int(m.group(1)),
                            "timeslots": m.group(2),
                            "slots": parse_timeslots(m.group(2)),
                            "signaling": m.group(3).strip(),
                        })
                elif c.startswith("channel-group "):
                    m = re.match(r"channel-group (\d+) timeslots (\S+)(?: speed (\d+))?", c)
                    if m:
                        ctrl["channel_groups"].append({
                            "id": int(m.group(1)),
                            "timeslots": m.group(2),
                            "slots": parse_timeslots(m.group(2)),
                            "speed": int(m.group(3)) if m.group(3) else 56,
                        })
            model["controllers"].append(ctrl)

        elif header == "voice register global":
            g = {"mode": None, "source_address": None, "port": None,
                 "max_dn": None, "max_pool": None, "raw_lines": children}
            for c in children:
                if c.startswith("mode "):
                    g["mode"] = c.split()[1]
                elif c.startswith("source-address "):
                    parts = c.split()
                    g["source_address"] = parts[1]
                    if "port" in parts:
                        g["port"] = int(parts[parts.index("port") + 1])
                elif c.startswith("max-dn "):
                    g["max_dn"] = int(c.split()[1])
                elif c.startswith("max-pool "):
                    g["max_pool"] = int(c.split()[1])
            model["voice_register_global"] = g

        elif header.startswith("voice register dn "):
            d = {"id": int(header.split()[3]), "number": None, "name": None,
                 "label": None, "raw_lines": children}
            for c in children:
                if c.startswith("number "):
                    d["number"] = c.split(None, 1)[1]
                elif c.startswith("name "):
                    d["name"] = c.split(None, 1)[1]
                elif c.startswith("label "):
                    d["label"] = c.split(None, 1)[1]
            model["voice_register_dns"].append(d)

        elif header.startswith("voice register pool "):
            p = {"id": int(header.split()[3]), "mac": None, "dns": {},
                 "description": None, "dtmf_relay": None, "codec": None,
                 "username": None, "raw_lines": children}
            for c in children:
                if c.startswith("id mac "):
                    p["mac"] = c.split()[2]
                elif c.startswith("id ip "):
                    p["mac"] = "ip:" + c.split()[2]
                elif c.startswith("number "):
                    m = re.match(r"number (\d+) dn (\d+)", c)
                    if m:
                        p["dns"][int(m.group(1))] = int(m.group(2))
                elif c.startswith("description "):
                    p["description"] = c.split(None, 1)[1]
                elif c.startswith("dtmf-relay "):
                    p["dtmf_relay"] = c.split(None, 1)[1]
                elif c.startswith("codec "):
                    p["codec"] = c.split(None, 1)[1]
                elif c.startswith("username "):
                    p["username"] = c.split()[1]
            model["voice_register_pools"].append(p)

        elif header.startswith("ephone-dn "):
            d = {"id": int(header.split()[1]), "number": None,
                 "name": None, "raw_lines": children}
            for c in children:
                if c.startswith("number "):
                    d["number"] = c.split(None, 1)[1]
                elif c.startswith("name "):
                    d["name"] = c.split(None, 1)[1]
            model["ephone_dns"].append(d)

        elif header.startswith("ephone ") and header.split()[1].isdigit():
            e = {"id": int(header.split()[1]), "mac": None,
                 "buttons": None, "type": None, "raw_lines": children}
            for c in children:
                if c.startswith("mac-address "):
                    e["mac"] = c.split()[1]
                elif c.startswith("button "):
                    e["buttons"] = c.split(None, 1)[1]
                elif c.startswith("type "):
                    e["type"] = c.split(None, 1)[1]
            model["ephones"].append(e)

        elif header == "telephony-service":
            model["telephony_service"] = {"raw_lines": children}

        elif header.startswith("tftp-server "):
            model["tftp_server_files"].append(header.split(None, 1)[1])

        elif header.startswith("router ospf "):
            proc = {
                "process_id": int(header.split()[2]),
                "router_id": None,
                "networks": [],
                "passive_default": False,
                "passive_interfaces": [],
                "no_passive_interfaces": [],
                "redistribute": [],
                "default_information": None,  # None | "" | "always ..."
                "raw_lines": children,
            }
            for c in children:
                if c.startswith("router-id "):
                    proc["router_id"] = c.split()[1]
                elif c.startswith("network "):
                    m = re.match(r"network (\S+) (\S+) area (\S+)", c)
                    if m:
                        proc["networks"].append({
                            "network": m.group(1), "wildcard": m.group(2),
                            "area": m.group(3)})
                elif c == "passive-interface default":
                    proc["passive_default"] = True
                elif c.startswith("no passive-interface "):
                    proc["no_passive_interfaces"].append(c.split(None, 2)[2])
                elif c.startswith("passive-interface "):
                    proc["passive_interfaces"].append(c.split(None, 1)[1])
                elif c.startswith("redistribute "):
                    proc["redistribute"].append(c.split(None, 1)[1])
                elif c.startswith("default-information originate"):
                    proc["default_information"] = \
                        c[len("default-information originate"):].strip()
            model["ospf"].append(proc)

        elif header.startswith("router eigrp "):
            proc = {"asn": header.split()[2], "networks": [],
                    "no_auto_summary": False, "redistribute": [],
                    "passive_interfaces": [], "eigrp_router_id": None,
                    "raw_lines": children}
            for c in children:
                if c.startswith("network "):
                    proc["networks"].append(c.split(None, 1)[1])
                elif c == "no auto-summary":
                    proc["no_auto_summary"] = True
                elif c.startswith("redistribute "):
                    proc["redistribute"].append(c.split(None, 1)[1])
                elif c.startswith("passive-interface "):
                    proc["passive_interfaces"].append(c.split(None, 1)[1])
                elif c.startswith("eigrp router-id "):
                    proc["eigrp_router_id"] = c.split()[-1]
            model["eigrp"].append(proc)

        elif header.startswith("router rip"):
            proc = {"version": None, "networks": [], "no_auto_summary": False,
                    "redistribute": [], "passive_interfaces": [],
                    "raw_lines": children}
            for c in children:
                if c.startswith("version "):
                    proc["version"] = c.split()[1]
                elif c.startswith("network "):
                    proc["networks"].append(c.split(None, 1)[1])
                elif c == "no auto-summary":
                    proc["no_auto_summary"] = True
                elif c.startswith("redistribute "):
                    proc["redistribute"].append(c.split(None, 1)[1])
                elif c.startswith("passive-interface "):
                    proc["passive_interfaces"].append(c.split(None, 1)[1])
            model["rip"] = proc

        elif header.startswith("router bgp "):
            proc = {"asn": header.split()[2], "router_id": None,
                    "neighbors": [], "networks": [], "redistribute": [],
                    "raw_lines": children}
            for c in children:
                m = re.match(r"neighbor (\S+) remote-as (\d+)", c)
                if m:
                    proc["neighbors"].append(
                        {"ip": m.group(1), "remote_as": m.group(2),
                         "description": None})
                    continue
                m = re.match(r"neighbor (\S+) description (.+)", c)
                if m:
                    for nb in proc["neighbors"]:
                        if nb["ip"] == m.group(1):
                            nb["description"] = m.group(2)
                elif c.startswith("bgp router-id "):
                    proc["router_id"] = c.split()[-1]
                elif c.startswith("network "):
                    proc["networks"].append(c.split(None, 1)[1])
                elif c.startswith("redistribute "):
                    proc["redistribute"].append(c.split(None, 1)[1])
            model["bgp"] = proc

        elif header.startswith("interface "):
            name = header.split(None, 1)[1]
            iface = {
                "name": name, "ip": None, "ip_unnumbered": None,
                "encapsulation": None, "dot1q": None, "dot1q_native": False,
                "description": None, "shutdown": False,
                "isdn_switch_type": None, "isdn_incoming_voice": False,
                "isdn_protocol_emulate": None, "trunk_group": None,
                "raw_lines": children,
            }
            for c in children:
                if c.startswith("ip address ") and "dhcp" not in c:
                    parts = c.split()
                    if len(parts) >= 4:
                        iface["ip"] = {"address": parts[2], "mask": parts[3]}
                elif c == "ip address dhcp" or c.startswith("ip address dhcp"):
                    iface["ip"] = {"address": "dhcp", "mask": ""}
                elif c.startswith("ip unnumbered "):
                    iface["ip_unnumbered"] = c.split(None, 2)[2]
                elif c.lower().startswith("encapsulation dot1q "):
                    parts = c.split()
                    iface["dot1q"] = int(parts[2])
                    iface["dot1q_native"] = "native" in parts
                elif c.startswith("encapsulation "):
                    iface["encapsulation"] = c.split(None, 1)[1]
                elif c.startswith("description "):
                    iface["description"] = c.split(None, 1)[1]
                elif c == "shutdown":
                    iface["shutdown"] = True
                elif c.startswith("isdn switch-type "):
                    iface["isdn_switch_type"] = c.split(None, 2)[2]
                elif c == "isdn incoming-voice voice":
                    iface["isdn_incoming_voice"] = True
                elif c.startswith("isdn protocol-emulate "):
                    iface["isdn_protocol_emulate"] = c.split(None, 2)[2]
                elif c.startswith("trunk-group "):
                    iface["trunk_group"] = c.split(None, 1)[1]
            model["interfaces"].append(iface)

        elif header.startswith("voice-port "):
            name = header.split(None, 1)[1]
            vp = {"name": name, "raw_lines": children, "description": None,
                  "signal": None, "station_id_number": None, "caller_id": False,
                  "plar": None, "plar_opx": False}
            for c in children:
                if c.startswith("connection plar "):
                    parts = c.split()
                    vp["plar_opx"] = "opx" in parts
                    vp["plar"] = parts[-1]
                elif c.startswith("description "):
                    vp["description"] = c.split(None, 1)[1]
                elif c.startswith("signal "):
                    vp["signal"] = c.split(None, 1)[1]
                elif c.startswith("station-id number "):
                    vp["station_id_number"] = c.split(None, 2)[2]
                elif c.startswith("caller-id enable"):
                    vp["caller_id"] = True
            model["voice_ports"].append(vp)

        elif header.startswith("dial-peer voice "):
            m = re.match(r"dial-peer voice (\d+) (\w+)", header)
            if not m:
                continue
            peer = {
                "tag": int(m.group(1)), "kind": m.group(2),
                "description": None, "destination_pattern": None,
                "incoming_called_number": None, "port": None,
                "session_target": None, "session_protocol": None,
                "codec": None, "voice_class_codec": None, "dtmf_relay": None,
                "direct_inward_dial": False, "forward_digits": None,
                "prefix": None, "service": None,
                "preference": None, "vad": None, "huntstop": False,
                "translation_profile_out": None, "translation_profile_in": None,
                "shutdown": False, "raw_lines": children,
            }
            for c in children:
                if c.startswith("description "):
                    peer["description"] = c.split(None, 1)[1]
                elif c.startswith("destination-pattern "):
                    peer["destination_pattern"] = c.split(None, 1)[1]
                elif c.startswith("incoming called-number "):
                    peer["incoming_called_number"] = c.split(None, 2)[2]
                elif c.startswith("port "):
                    peer["port"] = c.split(None, 1)[1]
                elif c.startswith("session target "):
                    peer["session_target"] = c.split(None, 2)[2]
                elif c.startswith("session protocol "):
                    peer["session_protocol"] = c.split(None, 2)[2]
                elif c.startswith("voice-class codec "):
                    peer["voice_class_codec"] = c.split(None, 2)[2]
                elif c.startswith("codec "):
                    peer["codec"] = c.split(None, 1)[1]
                elif c.startswith("dtmf-relay "):
                    peer["dtmf_relay"] = c.split(None, 1)[1]
                elif c == "direct-inward-dial":
                    peer["direct_inward_dial"] = True
                elif c.startswith("forward-digits "):
                    peer["forward_digits"] = c.split(None, 1)[1]
                elif c.startswith("prefix "):
                    peer["prefix"] = c.split(None, 1)[1]
                elif c.startswith("authentication username "):
                    peer["auth_username"] = c.split()[2]
                elif c.startswith("service "):
                    peer["service"] = c.split(None, 1)[1]
                elif c.startswith("preference "):
                    peer["preference"] = int(c.split()[1])
                elif c == "no vad":
                    peer["vad"] = False
                elif c == "vad":
                    peer["vad"] = True
                elif c == "huntstop":
                    peer["huntstop"] = True
                elif c.startswith("translation-profile outgoing "):
                    peer["translation_profile_out"] = c.split()[2]
                elif c.startswith("translation-profile incoming "):
                    peer["translation_profile_in"] = c.split()[2]
                elif c == "shutdown":
                    peer["shutdown"] = True
            model["dial_peers"].append(peer)

    return model
