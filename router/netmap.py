"""Network map discovery: merge CDP neighbors, interface subnets and
default routes from every managed device into a nodes+edges graph.

Sources of truth, in order of confidence:
  1. CDP neighbor detail  -> physical adjacency (port <-> port)
  2. shared IP subnets    -> L3 segments CDP can't see
  3. default routes / DHCP interfaces -> clouds (the unknown beyond)
"""
import ipaddress
import re

from .switch import short_ifname


def parse_cdp_detail(text):
    """`show cdp neighbors detail` -> [{device_id, ip, platform, caps,
    local_if, remote_if}] (one per adjacency, duplicates kept)."""
    out = []
    for block in re.split(r"^-{5,}\s*$", text.replace("\r", ""), flags=re.M):
        did = re.search(r"Device ID:\s*(\S+)", block)
        li = re.search(r"Interface:\s*([^,\s]+),\s*Port ID "
                       r"\(outgoing port\):\s*(.+)", block)
        if not (did and li):
            continue
        ip = re.search(r"IP address:\s*([\d.]+)", block)
        plat = re.search(r"Platform:\s*([^,]+),\s*Capabilities:\s*(.+)", block)
        out.append({
            "device_id": did.group(1),
            "ip": ip.group(1) if ip else None,
            "platform": (plat.group(1).strip() if plat else ""),
            "caps": (plat.group(2).strip() if plat else ""),
            "local_if": li.group(1),
            "remote_if": li.group(2).strip(),
        })
    return out


def classify(platform, caps):
    p, c = (platform or "").lower(), (caps or "").lower()
    if "phone" in p or "phone" in c:
        return "phone"
    if "router" in c:
        return "router"
    if "switch" in c:
        return "switch"
    return "host"


def _network(ip, mask):
    try:
        return str(ipaddress.ip_network(f"{ip}/{mask}", strict=False))
    except ValueError:
        return None


def build_map(devs):
    """devs: per managed device:
      {id, name, role, hostname, online, error?,
       interfaces: [{name, ip, mask, dhcp, live_ip, oper, description}],
       cdp: [parse_cdp_detail entries], defaults: [next-hop str]}
    Returns {nodes: [...], edges: [...]}."""
    nodes, edges = {}, {}

    def add_node(key, **kw):
        n = nodes.setdefault(key, {"key": key, "kind": "host", "label": key,
                                   "managed": False, "online": True,
                                   "detail": []})
        n.update({k: v for k, v in kw.items() if v is not None})
        return n

    def add_edge(a, aif, b, bif, kind="link", label=None):
        k = tuple(sorted([(a, short_ifname(aif or "")),
                          (b, short_ifname(bif or ""))]))
        e = edges.setdefault(k, {"a": k[0][0], "a_if": k[0][1],
                                 "b": k[1][0], "b_if": k[1][1],
                                 "kind": kind, "labels": []})
        if label and label not in e["labels"]:
            e["labels"].append(label)
        return e

    # managed nodes
    for d in devs:
        detail = []
        for i in d.get("interfaces", []):
            ip = i.get("live_ip") or i.get("ip")
            if ip:
                detail.append(f"{short_ifname(i['name'])}: {ip}")
        add_node(d["id"], kind=d.get("role") or "router",
                 label=d.get("hostname") or d.get("name") or d["id"],
                 managed=True, online=d.get("online", False),
                 detail=detail, error=d.get("error"))

    # resolve a CDP device-id / ip to a managed node key
    def resolve(entry):
        did = (entry.get("device_id") or "")
        first = did.split(".")[0].lower()
        for d in devs:
            hn = (d.get("hostname") or "").lower()
            if hn and (did.lower() == hn or did.lower().startswith(hn + ".")
                       or first == hn):
                return d["id"]
            for i in d.get("interfaces", []):
                if entry.get("ip") and entry["ip"] in (i.get("ip"),
                                                       i.get("live_ip")):
                    return d["id"]
        return None

    # 1) CDP adjacency
    for d in devs:
        for e in d.get("cdp", []):
            tgt = resolve(e)
            if tgt is None:
                tgt = e["device_id"].split(".")[0]
                add_node(tgt, kind=classify(e["platform"], e["caps"]),
                         label=e["device_id"].split(".")[0],
                         detail=[x for x in (e.get("ip"),
                                             e.get("platform")) if x])
            if tgt == d["id"]:
                continue
            add_edge(d["id"], e["local_if"], tgt, e["remote_if"])

    # 2) shared subnets -> labels on existing edges, or L3 edges CDP missed
    nets = {}
    for d in devs:
        for i in d.get("interfaces", []):
            ip = i.get("live_ip") or i.get("ip")
            if not ip or not i.get("mask"):
                continue
            net = _network(ip, i["mask"])
            if net and not net.endswith("/32"):
                nets.setdefault(net, []).append((d["id"], i["name"]))
    for net, members in nets.items():
        devs_in = sorted({m[0] for m in members})
        if len(devs_in) < 2:
            # single-device subnet: label any existing edge out of that
            # interface (e.g. the LAN toward the switch)
            for dev, ifname in members:
                for e in edges.values():
                    ifs = short_ifname(ifname)
                    if ((e["a"] == dev and e["a_if"] == ifs)
                            or (e["b"] == dev and e["b_if"] == ifs)):
                        if net not in e["labels"]:
                            e["labels"].append(net)
            continue
        for x in range(len(devs_in)):
            for y in range(x + 1, len(devs_in)):
                a, b = devs_in[x], devs_in[y]
                aif = next(m[1] for m in members if m[0] == a)
                bif = next(m[1] for m in members if m[0] == b)
                # attach to an existing physical edge between the pair
                hit = None
                for e in edges.values():
                    if {e["a"], e["b"]} == {a, b}:
                        hit = e
                        break
                e = hit or add_edge(a, aif, b, bif, kind="l3")
                if net not in e["labels"]:
                    e["labels"].append(net)

    # 3) clouds: DHCP upstreams and default routes to places we can't see
    known_nets = [ipaddress.ip_network(n) for n in nets]
    for d in devs:
        for i in d.get("interfaces", []):
            if i.get("dhcp"):
                key = f"cloud:{d['id']}:{i['name']}"
                lease = i.get("live_ip")
                add_node(key, kind="cloud",
                         label="DHCP upstream" + (" (no lease)"
                                                  if not lease else ""),
                         detail=[lease] if lease else [])
                add_edge(d["id"], i["name"], key, "",
                         label=(f"dhcp {lease}" if lease else "dhcp"))
        for hop in d.get("defaults", []):
            covered = False
            try:
                addr = ipaddress.ip_address(hop)
                covered = any(addr in n for n in known_nets)
            except ValueError:
                # default via an interface name — dhcp clouds cover those
                covered = True
            if not covered:
                key = f"cloud:default:{hop}"
                add_node(key, kind="cloud", label=f"default via {hop}")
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
        nodes[key] = {
            "key": key, "kind": KIND.get(d.get("type"), "host"),
            "label": d.get("name") or d.get("model") or d["mac"],
            "managed": False, "online": d.get("state") == 1, "unifi": True,
            "detail": [x for x in (d.get("ip"), d.get("model"),
                                   d.get("version")) if x],
        }

    def add_edge(a, aif, b, bif, label=None):
        e = {"a": a, "a_if": aif or "", "b": b, "b_if": bif or "",
             "kind": "link", "labels": [label] if label else []}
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
