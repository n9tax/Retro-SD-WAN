"""Minimal SNMPv2c client — just enough to read interface tables from Cisco
IOS: GET, GETBULK and multi-column table walks over UDP, plus the BER codec
they need. No dependencies, so it ships in the offline bundle as-is.

poll_interfaces() returns the same per-interface records as
traffic.parse_show_interfaces(), so the dashboard doesn't care whether a
device was read over SNMP or the CLI.
"""
import ipaddress
import os
import socket
import time

from .switch import short_ifname


class SnmpError(Exception):
    pass


class SnmpTimeout(SnmpError):
    pass


# ---------------- BER ----------------

INTEGER, OCTET_STRING, NULL, OID, SEQUENCE = 0x02, 0x04, 0x05, 0x06, 0x30
IPADDRESS, COUNTER32, GAUGE32, TIMETICKS, OPAQUE, COUNTER64 = 0x40, 0x41, 0x42, 0x43, 0x44, 0x46
NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB_VIEW = 0x80, 0x81, 0x82
GET, GETNEXT, RESPONSE, GETBULK = 0xA0, 0xA1, 0xA2, 0xA5
EXCEPTIONS = (NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB_VIEW)
ERRORS = {1: "tooBig", 2: "noSuchName", 3: "badValue", 4: "readOnly", 5: "genErr",
          6: "noAccess", 7: "wrongType", 16: "authorizationError"}


def _len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag, value):
    return bytes([tag]) + _len(len(value)) + value


def enc_int(n, tag=INTEGER):
    size = max(1, (n.bit_length() + 8) // 8)        # room for the sign bit
    return tlv(tag, n.to_bytes(size, "big", signed=True))


def enc_uint(n, tag):
    b = n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")
    if b[0] & 0x80:
        b = b"\x00" + b                               # keep it positive
    return tlv(tag, b)


def enc_oid(oid):
    parts = [int(x) for x in oid.strip(".").split(".")] if isinstance(oid, str) else list(oid)
    body = bytearray([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.append(0x80 | (p & 0x7F))
            p >>= 7
        body += bytes(reversed(chunk))
    return tlv(OID, bytes(body))


def dec_tlv(buf, pos):
    """-> (tag, value bytes, next position)."""
    if pos + 2 > len(buf):
        raise SnmpError("truncated BER")
    tag, n = buf[pos], buf[pos + 1]
    pos += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[pos:pos + k], "big")
        pos += k
    if pos + n > len(buf):
        raise SnmpError("truncated BER")
    return tag, buf[pos:pos + n], pos + n


def dec_oid(b):
    out = [b[0] // 40, b[0] % 40] if b[0] < 80 else [2, b[0] - 80]
    n = 0
    for x in b[1:]:
        n = (n << 7) | (x & 0x7F)
        if not x & 0x80:
            out.append(n)
            n = 0
    return tuple(out)


def dec_value(tag, v):
    if tag == INTEGER:
        return int.from_bytes(v, "big", signed=True)
    if tag in (COUNTER32, GAUGE32, TIMETICKS, COUNTER64):
        return int.from_bytes(v, "big")
    if tag == OID:
        return dec_oid(v)
    if tag == IPADDRESS:
        return ".".join(str(x) for x in v)
    if tag in (NULL,) + EXCEPTIONS:
        return None
    return bytes(v)                                     # OCTET STRING, Opaque


def oid_str(o):
    return ".".join(map(str, o))


def as_oid(o):
    return tuple(int(x) for x in o.strip(".").split(".")) if isinstance(o, str) else tuple(o)


# ---------------- messages ----------------

def encode_request(community, pdu_type, request_id, oids, non_repeaters=0, max_repetitions=0):
    vbs = b"".join(tlv(SEQUENCE, enc_oid(o) + tlv(NULL, b"")) for o in oids)
    if pdu_type == GETBULK:
        head = enc_int(request_id) + enc_int(non_repeaters) + enc_int(max_repetitions)
    else:
        head = enc_int(request_id) + enc_int(0) + enc_int(0)
    pdu = tlv(pdu_type, head + tlv(SEQUENCE, vbs))
    comm = community.encode() if isinstance(community, str) else community
    return tlv(SEQUENCE, enc_int(1) + tlv(OCTET_STRING, comm) + pdu)   # version 1 = v2c


def decode_message(data):
    """-> {version, community, type, request_id, error_status, error_index,
    varbinds: [(oid tuple, tag, value)]}."""
    tag, msg, _ = dec_tlv(data, 0)
    if tag != SEQUENCE:
        raise SnmpError("not an SNMP message")
    t, v, p = dec_tlv(msg, 0)
    version = int.from_bytes(v, "big")
    t, community, p = dec_tlv(msg, p)
    ptype, pdu, _ = dec_tlv(msg, p)
    t, v, q = dec_tlv(pdu, 0)
    rid = int.from_bytes(v, "big", signed=True)
    t, v, q = dec_tlv(pdu, q)
    err = int.from_bytes(v, "big", signed=True)
    t, v, q = dec_tlv(pdu, q)
    eidx = int.from_bytes(v, "big", signed=True)
    t, vbl, _ = dec_tlv(pdu, q)
    varbinds, r = [], 0
    while r < len(vbl):
        t, vb, r = dec_tlv(vbl, r)
        t1, o, s = dec_tlv(vb, 0)
        t2, val, _ = dec_tlv(vb, s)
        varbinds.append((dec_oid(o), t2, dec_value(t2, val)))
    return {"version": version, "community": bytes(community), "type": ptype,
            "request_id": rid, "error_status": err, "error_index": eidx,
            "varbinds": varbinds}


# ---------------- client ----------------

class Snmp:
    """One SNMPv2c agent. Not thread-safe: use one per thread / poll."""

    def __init__(self, host, community, port=161, timeout=2.0, retries=1):
        self.addr = (host, int(port))
        self.community = community
        self.timeout, self.retries = timeout, retries
        info = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)[0]
        self.sock = socket.socket(info[0], socket.SOCK_DGRAM)
        self.sock.settimeout(timeout)
        self.addr = info[4]

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _request(self, pdu_type, oids, **kw):
        rid = int.from_bytes(os.urandom(4), "big") & 0x7FFFFFFF
        pkt = encode_request(self.community, pdu_type, rid, oids, **kw)
        for _attempt in range(self.retries + 1):
            self.sock.sendto(pkt, self.addr)
            deadline = time.monotonic() + self.timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.sock.settimeout(left)
                try:
                    data, _ = self.sock.recvfrom(65535)
                except socket.timeout:
                    break
                except ConnectionRefusedError:
                    raise SnmpError("port unreachable (no SNMP agent?)")
                try:
                    msg = decode_message(data)
                except SnmpError:
                    continue
                if msg["type"] == RESPONSE and msg["request_id"] == rid:
                    return msg
        raise SnmpTimeout("no answer (wrong community, or this server not "
                          "permitted by the device's SNMP access list?)")

    def get(self, oids):
        """{oid tuple: value} (None for noSuchObject/Instance)."""
        msg = self._request(GET, [as_oid(o) for o in oids])
        if msg["error_status"]:
            raise SnmpError(ERRORS.get(msg["error_status"], str(msg["error_status"])))
        return {o: (None if t in EXCEPTIONS else v) for o, t, v in msg["varbinds"]}

    def walk(self, columns, max_repetitions=10):
        """Walk several table columns side by side with GETBULK.
        -> {column oid tuple: {index tuple: value}}. A column the agent
        doesn't have comes back empty."""
        cols = [as_oid(c) for c in columns]
        out = {c: {} for c in cols}
        cursor = {c: c for c in cols}                   # last OID seen per column
        active = list(cols)
        reps = max_repetitions
        while active:
            msg = self._request(GETBULK, [cursor[c] for c in active],
                                non_repeaters=0, max_repetitions=reps)
            if msg["error_status"] == 1 and reps > 1:   # tooBig: ask for less
                reps = max(1, reps // 2)
                continue
            if msg["error_status"]:
                raise SnmpError(ERRORS.get(msg["error_status"], str(msg["error_status"])))
            vbs = msg["varbinds"]
            if not vbs:
                break
            done = set()
            # the response interleaves the columns row by row; an agent short
            # of room cuts it anywhere, so walk it by position
            for k, (o, t, v) in enumerate(vbs):
                c = active[k % len(active)]
                if c in done:
                    continue
                if t == END_OF_MIB_VIEW or o[:len(c)] != c or o <= cursor[c]:
                    done.add(c)
                    continue
                out[c][o[len(c):]] = v
                cursor[c] = o
            active = [c for c in active if c not in done]
        return out


# ---------------- interface table -> dashboard records ----------------

SYS = {"descr": "1.3.6.1.2.1.1.1.0", "uptime": "1.3.6.1.2.1.1.3.0",
       "name": "1.3.6.1.2.1.1.5.0", "location": "1.3.6.1.2.1.1.6.0"}
IF_COLS = {
    "descr": "1.3.6.1.2.1.2.2.1.2", "type": "1.3.6.1.2.1.2.2.1.3",
    "admin": "1.3.6.1.2.1.2.2.1.7", "oper": "1.3.6.1.2.1.2.2.1.8",
    "in32": "1.3.6.1.2.1.2.2.1.10", "in_disc": "1.3.6.1.2.1.2.2.1.13",
    "in_err": "1.3.6.1.2.1.2.2.1.14", "out32": "1.3.6.1.2.1.2.2.1.16",
    "out_disc": "1.3.6.1.2.1.2.2.1.19", "out_err": "1.3.6.1.2.1.2.2.1.20",
    "name": "1.3.6.1.2.1.31.1.1.1.1", "in64": "1.3.6.1.2.1.31.1.1.1.6",
    "out64": "1.3.6.1.2.1.31.1.1.1.10", "speed": "1.3.6.1.2.1.31.1.1.1.15",
    "alias": "1.3.6.1.2.1.31.1.1.1.18",
}
IP_COLS = {"ifindex": "1.3.6.1.2.1.4.20.1.2", "mask": "1.3.6.1.2.1.4.20.1.3"}
# CISCO-ERR-DISABLE-MIB cErrDisableIfStatusCause: rows only for err-disabled ports
ERRDISABLE = "1.3.6.1.4.1.9.9.548.1.3.1.1.2"
ETHERNET_TYPES = {6, 62, 69, 117}
# entries in a Cisco ifTable that aren't interfaces anyone watches
_SKIP = ("Null", "NVI", "EOBC", "unrouted VLAN", "VoIP-Null", "StackPort", "StackSub",
         "Stack", "Embedded-Service-Engine", "Bluetooth", "Async", "Group-Async",
         "SPAN RP", "SPAN SP", "Control Plane")


def _text(v):
    return v.decode("utf-8", "replace").strip() if isinstance(v, bytes) else (v or "")


def poll_interfaces(host, community, port=161, timeout=2.0, retries=1):
    """Read one device: -> (records like traffic.parse_show_interfaces(),
    system info {name, descr, location, uptime_s})."""
    with Snmp(host, community, port, timeout, retries) as s:
        sysv = s.get(list(SYS.values()))
        sysinfo = {k: sysv.get(as_oid(o)) for k, o in SYS.items()}
        cols = s.walk(list(IF_COLS.values()))
        ip = s.walk(list(IP_COLS.values()))
        try:
            errd = s.walk([ERRDISABLE])[as_oid(ERRDISABLE)]
        except SnmpError:
            errd = {}
    col = {k: cols[as_oid(o)] for k, o in IF_COLS.items()}
    ips = {}
    for idx, ifindex in ip[as_oid(IP_COLS["ifindex"])].items():
        addr = ".".join(map(str, idx))
        mask = ip[as_oid(IP_COLS["mask"])].get(idx)
        try:
            plen = ipaddress.ip_network(f"0.0.0.0/{mask}").prefixlen if mask else 32
        except ValueError:
            plen = 32
        ips.setdefault(ifindex, f"{addr}/{plen}")
    errd_ifs = {idx[0] for idx in errd}

    out = []
    for idx in sorted(col["descr"], key=lambda i: i[0]):
        name = _text(col["descr"][idx])
        if not name or name.startswith(_SKIP):
            continue
        admin, oper = col["admin"].get(idx), col["oper"].get(idx)
        ethernet = col["type"].get(idx) in ETHERNET_TYPES
        if admin == 2:
            status, proto, reason = "administratively down", "down", ""
        elif oper == 1:
            status, proto, reason = "up", "up", ""
        else:
            status, proto = "down", "down"
            # a physical port with no link is IOS's "notconnect"
            reason = "notconnect" if ethernet and oper in (2, 7) else ""
        if idx[0] in errd_ifs:
            status, proto, reason = "down", "down", "err-disabled"
        in_b = col["in64"].get(idx, col["in32"].get(idx))
        out_b = col["out64"].get(idx, col["out32"].get(idx))
        speed = col["speed"].get(idx)
        out.append({
            "name": name, "short": _text(col["name"].get(idx)) or short_ifname(name),
            "status": status, "protocol": proto, "reason": reason,
            "description": _text(col["alias"].get(idx)), "ip": ips.get(idx[0]),
            "bw_kbps": speed * 1000 if speed else None,
            "duplex": None, "speed": (f"{speed}Mb/s" if speed else None),
            "in_bytes": in_b, "out_bytes": out_b, "in_pkts": None, "out_pkts": None,
            "in_errors": col["in_err"].get(idx), "out_errors": col["out_err"].get(idx),
            "in_drops": col["in_disc"].get(idx), "out_drops": col["out_disc"].get(idx),
            # SNMP has no load-interval average: the first poll has no rate
            "avg_in_bps": None, "avg_out_bps": None, "avg_window": None,
        })
    info = {"name": _text(sysinfo["name"]), "descr": _text(sysinfo["descr"]),
            "location": _text(sysinfo["location"]),
            "uptime_s": (sysinfo["uptime"] or 0) // 100 if sysinfo["uptime"] is not None else None}
    return out, info
