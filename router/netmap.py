"""Network map discovery: merge CDP/LLDP neighbors, interface subnets and
default routes from every managed device into a nodes+edges graph.

Sources of truth, in order of confidence:
  1. CDP / LLDP neighbor detail -> physical adjacency (port <-> port).
     LLDP matters for radio and microwave gear that doesn't speak CDP.
  2. shared IP subnets -> labels on those links, L3 links CDP can't see,
     and a segment node for any subnet shared by three or more devices
  3. default routes / DHCP interfaces -> clouds (the unknown beyond)

Layout is the browser's job (static/app.js); this module only says what
exists and how it connects.
"""
import ipaddress
import re

from .switch import short_ifname


def parse_cdp_detail(text):
    """`show cdp neighbors detail` -> [{device_id, ip, platform, caps,
    local_if, remote_if, proto}] (one per adjacency, duplicates kept)."""
    out = []
    for block in re.split(r"^-{5,}\s*$", text.replace("\r", ""), flags=re.M):
        did = re.search(r"Device ID:\s*(\S+)", block)
        li = re.search(r"Interface:\s*([^,\s]+),\s*Port ID "
                       r"\(outgoing port\):\s*(.+)", block)
        if not (did and li):
            continue
        ip = re.search(r"IP(?:v4)? [Aa]ddress:\s*([\d.]+)", block)
        plat = re.search(r"Platform:\s*([^,]+),\s*Capabilities:\s*(.+)", block)
        out.append({
            "proto": "cdp",
            "device_id": did.group(1),
            "ip": ip.group(1) if ip else None,
            "platform": (plat.group(1).strip() if plat else ""),
            "caps": (plat.group(2).strip() if plat else ""),
            "local_if": li.group(1),
            "remote_if": li.group(2).strip(),
        })
    return out


# LLDP capability letters (IEEE 802.1AB), as IOS prints them
_LLDP_CAPS = {"R": "Router", "B": "Bridge", "W": "WLAN", "T": "Telephone",
              "S": "Station", "P": "Repeater", "C": "DOCSIS", "O": "Other"}


def parse_lldp_detail(text):
    """`show lldp neighbors detail` -> same shape as parse_cdp_detail.
    Returns [] when LLDP isn't running ("% LLDP is not enabled")."""
    out = []
    for block in re.split(r"^-{5,}\s*$", text.replace("\r", ""), flags=re.M):
        li = re.search(r"^Local Intf:\s*(\S+)", block, re.M)
        if not li:
            continue
        name = re.search(r"^System Name:\s*(.+)$", block, re.M)
        chassis = re.search(r"^Chassis id:\s*(\S+)", block, re.M)
        port = re.search(r"^Port id:\s*(.+)$", block, re.M)
        ip = re.search(r"^\s+IP:\s*([\d.]+)", block, re.M)
        desc = re.search(r"^System Description:\s*\n?(.+)$", block, re.M)
        caps = re.search(r"^Enabled Capabilities:\s*(.+)$", block, re.M)
        did = name.group(1).strip() if name else ""
        if not did or did.lower() == "not advertised":
            did = chassis.group(1) if chassis else ""
        if not did:
            continue
        letters = [c.strip() for c in (caps.group(1) if caps else "").split(",")]
        out.append({
            "proto": "lldp",
            "device_id": did,
            "ip": ip.group(1) if ip else None,
            "platform": (desc.group(1).strip()[:60] if desc else ""),
            "caps": " ".join(_LLDP_CAPS.get(c, c) for c in letters if c),
            "local_if": li.group(1),
            "remote_if": port.group(1).strip() if port else "",
        })
    return out


def classify(platform, caps):
    c = (caps or "").lower().split()
    # before the bridge/switch test: a desk phone passes the PC behind it
    # through, so it says "Two-port Mac Relay" or "Bridge" as well
    if "phone" in c or "telephone" in c:
        return "phone"
    if "router" in c:
        return "router"
    # LLDP "Bridge" is a switch (or a bridging radio); CDP "Trans-Bridge"
    # alone is what access points report
    if "switch" in c or "bridge" in c:
        return "switch"
    return "host"


def short_name(device_id):
    """CDP/LLDP device ids carry the domain (and sometimes a serial in
    parentheses); the map keys on the bare hostname."""
    return re.sub(r"\(.*\)$", "", (device_id or "")).split(".")[0]


def _network(ip, mask):
    try:
        return str(ipaddress.ip_network(f"{ip}/{mask}", strict=False))
    except ValueError:
        return None


def compact_ports(names):
    """['Fa0/9', 'Fa0/10', ..., 'Fa0/16'] -> 'Fa0/9-16' (runs per prefix)."""
    runs, order, other = {}, [], []
    for n in dict.fromkeys(names):
        m = re.match(r"^(.*?)(\d+)$", n)
        if not m:
            other.append(n)
            continue
        if m.group(1) not in runs:
            runs[m.group(1)] = []
            order.append(m.group(1))
        runs[m.group(1)].append(int(m.group(2)))
    out = []
    for p in order:
        ks = sorted(set(runs[p]))
        i = 0
        while i < len(ks):
            j = i
            while j + 1 < len(ks) and ks[j + 1] == ks[j] + 1:
                j += 1
            out.append(f"{p}{ks[i]}" + (f"-{ks[j]}" if j > i else ""))
            i = j + 1
    return ",".join(out + other)


def _fold_shared_ports(edges):
    """One port can only hold one cable. When a port hears several ports of
    the same neighbour (a GRWIC switch module's front ports all bridging onto
    the router uplink, a hub, ...), CDP reports each as a neighbour; fold
    every link edge between a pair that shares a port on either side into
    one, listing the far ports ('Fa0/9-16'). Parallel cables — distinct
    ports at both ends — stay separate."""
    by_pair = {}
    for k, e in edges.items():
        if e["kind"] == "link":
            by_pair.setdefault((e["a"], e["b"]), []).append(k)
    for (a, b), keys in by_pair.items():
        if len(keys) < 2:
            continue
        parent = {k: k for k in keys}

        def find(x):
            while parent[x] != x:
                x = parent[x]
            return x
        seen = {}
        for k in keys:
            for side in ("a", "b"):
                port = edges[k][side + "_if"]
                if not port:
                    continue
                if (side, port) in seen:
                    parent[find(k)] = find(seen[(side, port)])
                else:
                    seen[(side, port)] = k
        groups = {}
        for k in keys:
            groups.setdefault(find(k), []).append(k)
        for grp in groups.values():
            if len(grp) < 2:
                continue
            es = [edges.pop(k) for k in grp]
            edges[("folded",) + grp[0]] = {
                "a": a, "b": b,
                "a_if": compact_ports([e["a_if"] for e in es if e["a_if"]]),
                "b_if": compact_ports([e["b_if"] for e in es if e["b_if"]]),
                "kind": "link",
                "labels": list(dict.fromkeys(l for e in es for l in e["labels"])),
                "via": list(dict.fromkeys(v for e in es for v in e["via"])),
            }


def _prefixlen(mask):
    try:
        return ipaddress.ip_network(f"0.0.0.0/{mask}").prefixlen
    except ValueError:
        return None


def build_map(devs):
    """devs: per managed device:
      {id, name, role, hostname, online, stale?, error?,
       interfaces: [{name, ip, mask, dhcp, live_ip, oper, description}],
       neighbors: [parse_cdp_detail / parse_lldp_detail entries],
       defaults: [next-hop str]}
    Returns {nodes: [...], edges: [...]}. Node keys are the device id for
    managed devices, the bare hostname for discovered ones."""
    nodes, edges = {}, {}

    def add_node(key, **kw):
        n = nodes.setdefault(key, {"key": key, "kind": "host", "label": key,
                                   "hostname": key, "managed": False,
                                   "online": True, "detail": [], "ips": []})
        for k, v in kw.items():
            if v is None:
                continue
            if k in ("detail", "ips"):
                n[k] += [x for x in v if x not in n[k]]
            else:
                n[k] = v
        return n

    def add_edge(a, aif, b, bif, kind="link", label=None, via=None):
        k = tuple(sorted([(a, short_ifname(aif or "")),
                          (b, short_ifname(bif or ""))]))
        e = edges.get(k)
        if e is None:
            e = edges[k] = {"a": k[0][0], "a_if": k[0][1],
                            "b": k[1][0], "b_if": k[1][1],
                            "kind": kind, "labels": [], "via": []}
        elif kind == "link":
            e["kind"] = "link"     # physical evidence beats an L3 guess
        if label and label not in e["labels"]:
            e["labels"].append(label)
        if via and via not in e["via"]:
            e["via"].append(via)
        return e

    # managed nodes
    for d in devs:
        detail, ips = [], []
        for i in d.get("interfaces", []):
            ip = i.get("live_ip") or i.get("ip")
            if ip:
                plen = _prefixlen(i.get("mask")) if i.get("mask") else None
                detail.append(f"{short_ifname(i['name'])}: {ip}"
                              + (f"/{plen}" if plen is not None else ""))
                ips.append(ip)
        add_node(d["id"], kind=d.get("role") or "router",
                 label=d.get("hostname") or d.get("name") or d["id"],
                 hostname=d.get("hostname") or d.get("name") or d["id"],
                 managed=True, device_id=d["id"],
                 online=d.get("online", False), stale=d.get("stale", False),
                 detail=detail, ips=ips, error=d.get("error"))

    # resolve a neighbor's device-id / ip to a managed node key
    def resolve(entry):
        first = short_name(entry.get("device_id")).lower()
        for d in devs:
            # a device that has never answered has no hostname yet: its
            # configured name is the best guess, so its neighbours' CDP
            # reports of it don't create a second, unmonitored copy
            hn = short_name(d.get("hostname") or d.get("name") or "").lower()
            if hn and first == hn:
                return d["id"]
        if entry.get("ip"):
            for d in devs:
                for i in d.get("interfaces", []):
                    if entry["ip"] in (i.get("ip"), i.get("live_ip")):
                        return d["id"]
        return None

    # 1) physical adjacency. CDP first: when LLDP reports the same port
    # toward the same neighbor it's the same cable, not a second one.
    for d in devs:
        seen = set()
        nbrs = sorted(d.get("neighbors", []),
                      key=lambda e: e.get("proto") != "cdp")
        for e in nbrs:
            tgt = resolve(e)
            if tgt is None:
                tgt = short_name(e["device_id"])
                add_node(tgt, kind=classify(e["platform"], e["caps"]),
                         label=tgt, hostname=tgt,
                         platform=e.get("platform") or None,
                         detail=[x for x in (e.get("ip"), e.get("platform"))
                                 if x],
                         ips=[e["ip"]] if e.get("ip") else [])
            if tgt == d["id"]:
                continue
            mark = (short_ifname(e["local_if"]), tgt)
            if mark in seen and e.get("proto") != "cdp":
                continue
            seen.add(mark)
            add_edge(d["id"], e["local_if"], tgt, e["remote_if"],
                     via=e.get("proto"))
    _fold_shared_ports(edges)

    # 2) shared subnets
    nets = {}
    for d in devs:
        for i in d.get("interfaces", []):
            ip = i.get("live_ip") or i.get("ip")
            if not ip or not i.get("mask"):
                continue
            net = _network(ip, i["mask"])
            if net and not net.endswith("/32"):
                nets.setdefault(net, []).append((d["id"], i["name"]))

    def edges_on(dev, ifname):
        ifs = short_ifname(ifname)
        return [e for e in edges.values()
                if (e["a"] == dev and e["a_if"] == ifs)
                or (e["b"] == dev and e["b_if"] == ifs)]

    for net, members in sorted(nets.items()):
        devs_in = sorted({m[0] for m in members})
        if len(devs_in) == 1:
            # only one managed device on it: label the physical link out of
            # that interface (e.g. a transit /30 toward an unmanaged radio)
            for dev, ifname in members:
                for e in edges_on(dev, ifname):
                    if net not in e["labels"]:
                        e["labels"].append(net)
        elif len(devs_in) == 2:
            a, b = devs_in
            aif = next(m[1] for m in members if m[0] == a)
            bif = next(m[1] for m in members if m[0] == b)
            pair = [e for e in edges.values() if {e["a"], e["b"]} == {a, b}]
            # the cable on the subnet's own interfaces, else any a<->b link
            exact = [e for e in pair
                     if {(e["a"], e["a_if"]), (e["b"], e["b_if"])}
                     == {(a, short_ifname(aif)), (b, short_ifname(bif))}]
            e = (exact or pair or [None])[0] or add_edge(
                a, aif, b, bif, kind="l3", via="subnet")
            if net not in e["labels"]:
                e["labels"].append(net)
        else:
            # a shared segment: one node, a spoke per member, instead of a
            # clique of pairwise lines that buries the picture
            key = f"net:{net}"
            add_node(key, kind="lan", label=net, hostname=key,
                     detail=[f"{nodes[m[0]]['label']} {short_ifname(m[1])}"
                             for m in members])
            for dev, ifname in members:
                add_edge(dev, ifname, key, "", kind="member", via="subnet")

    # 3) clouds: DHCP upstreams and default routes to places we can't see.
    # A next hop is "seen" when it's a device on the map, or sits in a LAN
    # two of our devices share (an HSRP/VRRP address, say). A /30 toward an
    # ISP only has our end on the map, so its far end is still a cloud.
    known_nets = [ipaddress.ip_network(n) for n, m in nets.items()
                  if len({x[0] for x in m}) >= 2]
    known_ips = {ip for n in nodes.values() for ip in n.get("ips", [])}
    for d in devs:
        for i in d.get("interfaces", []):
            if i.get("dhcp"):
                key = f"cloud:{d['id']}:{i['name']}"
                lease = i.get("live_ip")
                add_node(key, kind="cloud",
                         label="DHCP upstream" + (" (no lease)"
                                                  if not lease else ""),
                         hostname=key, detail=[lease] if lease else [])
                add_edge(d["id"], i["name"], key, "",
                         label=(f"dhcp {lease}" if lease else "dhcp"))
        for hop in d.get("defaults", []):
            if hop in known_ips:
                continue          # the gateway is already on the map
            covered = False
            try:
                addr = ipaddress.ip_address(hop)
                covered = any(addr in n for n in known_nets)
            except ValueError:
                # default via an interface name — dhcp clouds cover those
                covered = True
            if not covered:
                key = f"cloud:default:{hop}"
                add_node(key, kind="cloud", label=f"default via {hop}",
                         hostname=key)
                add_edge(d["id"], "", key, "", label="0.0.0.0/0")

    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


def merge_unifi(graph, udevs, unets):
    """Fold UniFi controller inventory into a built map: devices become
    nodes, uplinks become edges, and any 'default via X' cloud whose X
    lives on UniFi turf gets replaced by the real gateway."""
    nodes = {n["key"]: n for n in graph["nodes"]}
    KIND = {"ugw": "router", "udm": "router", "uxg": "router",
            "usw": "switch", "uap": "host"}

    by_mac = {}
    for d in udevs:
        key = f"unifi:{d['mac']}"
        by_mac[d["mac"]] = key
        label = d.get("name") or d.get("model") or d["mac"]
        nodes[key] = {
            "key": key, "kind": KIND.get(d.get("type"), "host"),
            "label": label, "hostname": label,
            "managed": False, "online": d.get("state") == 1, "unifi": True,
            "detail": [x for x in (d.get("ip"), d.get("model"),
                                   d.get("version")) if x],
            "ips": [d["ip"]] if d.get("ip") else [],
        }

    def add_edge(a, aif, b, bif, label=None):
        e = {"a": a, "a_if": aif or "", "b": b, "b_if": bif or "",
             "kind": "link", "labels": [label] if label else [],
             "via": ["unifi"]}
        for x in graph["edges"]:
            if {(x["a"], x["a_if"]), (x["b"], x["b_if"])} == \
               {(a, aif or ""), (b, bif or "")}:
                return x
        graph["edges"].append(e)
        return e

    gateway = next((d for d in udevs
                    if d.get("type") in ("ugw", "udm", "uxg")), None)

    # intra-UniFi uplinks
    for d in udevs:
        up = d.get("uplink_mac")
        if up and up in by_mac:
            add_edge(f"unifi:{d['mac']}", "",
                     by_mac[up],
                     f"port {d.get('uplink_port')}"
                     if d.get("uplink_port") else "")

    # the gateway's WAN is, by definition, a cloud
    if gateway:
        gkey = f"unifi:{gateway['mac']}"
        for n in (unets or [])[:12]:
            if n.get("ip_subnet"):
                nodes[gkey]["detail"].append(
                    f"{n.get('name')}: {n['ip_subnet']}"
                    + (f" (vlan {n['vlan']})" if n.get("vlan") else ""))
        nodes.setdefault("cloud:internet", {
            "key": "cloud:internet", "kind": "cloud", "label": "Internet",
            "managed": False, "online": True, "detail": []})
        add_edge(gkey, "WAN", "cloud:internet", "")

    # replace default-route clouds that point into UniFi territory
    subnets = []
    for n in unets or []:
        try:
            subnets.append(ipaddress.ip_network(n.get("ip_subnet"),
                                                strict=False))
        except (TypeError, ValueError):
            pass
    for key in [k for k in nodes if k.startswith("cloud:default:")]:
        hop = key.rsplit(":", 1)[1]
        target = None
        for d in udevs:
            if d.get("ip") == hop:
                target = f"unifi:{d['mac']}"
        if target is None and gateway:
            try:
                if any(ipaddress.ip_address(hop) in s for s in subnets):
                    target = f"unifi:{gateway['mac']}"
            except ValueError:
                pass
        if target:
            for e in graph["edges"]:
                for side in ("a", "b"):
                    if e[side] == key:
                        e[side] = target
                        e[side + "_if"] = ""
                        if f"via {hop}" not in e["labels"]:
                            e["labels"].append(f"via {hop}")
            del nodes[key]

    graph["nodes"] = list(nodes.values())
    return graph
