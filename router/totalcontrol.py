"""USRobotics / 3Com Total Control chassis: HiPer ARC CLI + NMC SNMP.

Two management planes, matching how the chassis is actually built:

- The HiPer ARC (gateway card) runs its own TCP/IP stack and a telnet
  CLI (`HiPer>>`). It owns everything PPP: dial-in users, IP pools, who
  is connected on which modem. ArcSession drives it.
- The NMC (slot 17) is the only SNMP agent for the other cards. The
  HiPer DSP and the T1 side have no IP of their own, so per-modem call
  state, spans, timeslots, PSUs and fans all come from the NMC over
  SNMPv1. NmcClient shells out to net-snmp (snmpwalk/snmpget/snmpset).

Formats here come from the 4.1/4.5 HiPer ARC references, real output
quoted on the usr-tc mailing list, and the NMC 8.7.3 MIB set. They have
NOT yet been checked against this particular chassis — verify on first
contact, the same way the trunk-timeslot parser was corrected.
"""
import re
import subprocess
import threading
import time

from . import tc_mibdata as M
from .generate import ValidationError
from .transport import SerialTransport, TelnetTransport


class TcError(Exception):
    pass


# =====================================================================
# HiPer ARC telnet CLI
# =====================================================================

LOGIN_RE = re.compile(r"(?i)(login|user ?name)\s*:\s*$")
PASSWORD_RE = re.compile(r"(?i)password\s*:\s*$")
ARC_PROMPT_RE = re.compile(r"(?m)^([^\r\n]*>>)\s*$")
MORE_RE = re.compile(r"--\s*More\s*--\s*$", re.I)
# a yes/no question we did not expect: never auto-confirm on this card —
# `delete configuration` wipes it behind an undocumented confirmation
QUESTION_RE = re.compile(r"(?i)(\(y(es)?/n(o)?\)|\[y(es)?/n(o)?\]|"
                         r"are you sure|confirm)[^\n]*[?:]?\s*$")
LOGIN_FAIL_RE = re.compile(r"(?i)(login incorrect|invalid login|"
                           r"access denied|authentication failed)")
# ARC prints nothing on success and `ERROR - <text>` on failure
ARC_ERROR_RE = re.compile(r"(?im)^\s*(ERROR\b|Invalid|Unknown command|"
                          r"Ambiguous|Incomplete command)")
# async facility events that can land between command and prompt
EVENT_RE = re.compile(r'^\s*At \d\d:\d\d:\d\d, Facility "')

# Commands the app refuses to send: they wipe or reboot the card, drop
# every call, or kill internal processes. Use the console for these.
ARC_BLOCKED = ("delete configuration", "delete file", "reboot", "reset",
               "kill", "format", "_quicksetup", "erase")


def arc_blocked(cmd):
    c = " ".join((cmd or "").lower().split())
    return next((b for b in ARC_BLOCKED if c == b or c.startswith(b + " ")),
                None)


class ArcSession:
    """Thread-safe HiPer ARC CLI session (same interface as RouterSession:
    connect/disconnect/run/apply_config/save_config/describe)."""

    def __init__(self, settings_getter):
        self._get_settings = settings_getter
        self.lock = threading.RLock()
        self.transport = None
        self.hostname = None
        self.last_error = None
        self._prompt = None
        self._pushback = b""

    @property
    def connected(self):
        return self.transport is not None

    def describe(self):
        return self.transport.describe() if self.transport else "disconnected"

    def connect(self, kind=None):
        with self.lock:
            self.disconnect()
            cfg = self._get_settings()
            kind = kind or cfg.get("transport", "telnet")
            try:
                if kind == "serial":
                    s = cfg.get("serial", {})
                    self.transport = SerialTransport(
                        s.get("port", "/dev/ttyUSB0"), int(s.get("baud", 9600)))
                else:
                    t = cfg.get("telnet", {})
                    if not t.get("host"):
                        raise TcError("no HiPer ARC address configured")
                    self.transport = TelnetTransport(
                        t["host"], int(t.get("port", 23)))
                self._login(cfg)
                # paging off for this session only; harmless if unsupported
                self._exec("disable command local_terminal_settings_page_breaks",
                           timeout=10)
            except Exception as e:
                self.disconnect()
                self.last_error = str(e)
                raise TcError(f"HiPer ARC connect failed: {e}") from e
            self.last_error = None
            return self.describe()

    def disconnect(self):
        """Always `logout` first: the ARC cannot clear an abandoned telnet
        session without a reboot, and they pile up in `list sessions`."""
        with self.lock:
            if self.transport:
                try:
                    if self._prompt:
                        self.transport.write(b"logout\r")
                        time.sleep(0.3)
                except Exception:
                    pass
                self.transport.close()
                self.transport = None
            self._prompt = None

    def ensure_connected(self):
        with self.lock:
            if not self.transport:
                self.connect()

    # ---------- low level ----------

    def _read_until(self, done, timeout):
        buf = bytearray(self._pushback)
        self._pushback = b""
        if buf and done(buf.decode("ascii", "replace")):
            return buf.decode("ascii", "replace")
        deadline = time.time() + timeout
        paged_to = 0       # buffer offset of the last pager prompt answered
        while time.time() < deadline:
            chunk = self.transport.read_available()
            if chunk:
                buf += chunk
                # the ARC wipes "-- More --" with spaces, so the same prompt
                # still matches at the tail — answer each one only once, or
                # the extra ESC lands on the front of the next command
                tail = buf[max(paged_to, len(buf) - 160):].decode(
                    "ascii", "replace")
                if MORE_RE.search(tail):
                    self.transport.write(b"\x1b")      # ESC = next page
                    paged_to = len(buf)
                    continue
                text = buf.decode("ascii", "replace")
                if done(text):
                    return text
            else:
                time.sleep(0.03)
        raise TcError("timeout waiting for the HiPer ARC; last output:\n"
                      + buf[-300:].decode("ascii", "replace"))

    def _login(self, cfg):
        user = cfg.get("login_username") or "adm"
        pw = cfg.get("login_password") or ""
        # telnet prints the banner on its own; a CR sent into a fresh Login:
        # prompt is taken as an empty username. Only nudge a silent line
        # (a serial console whose prompt scrolled by long ago).
        if not self._wait_quiet_banner(3.0):
            self.transport.write(b"\r")
        sent_user = sent_pw = False
        deadline = time.time() + 25
        while time.time() < deadline:
            text = self._read_until(
                lambda t: (LOGIN_RE.search(t[-60:]) or PASSWORD_RE.search(t[-60:])
                           or ARC_PROMPT_RE.search(t[-120:])
                           or LOGIN_FAIL_RE.search(t)),
                timeout=max(1, deadline - time.time()))
            tail = text[-120:]
            if LOGIN_FAIL_RE.search(text) and sent_pw:
                raise TcError("login rejected — check the HiPer ARC username "
                              "and password")
            m = ARC_PROMPT_RE.search(tail)
            if m and not LOGIN_RE.search(tail[-60:]):
                self._prompt = m.group(1).strip()
                self.hostname = self._prompt.rstrip(">").strip() or "HiPer"
                return
            if PASSWORD_RE.search(tail[-60:]):
                if sent_pw:
                    raise TcError("password prompt repeated — wrong password")
                self.transport.write(pw.encode() + b"\r")
                sent_pw = True
            elif LOGIN_RE.search(tail[-60:]):
                if sent_user:
                    raise TcError("login prompt repeated — wrong username "
                                  "or password")
                self.transport.write(user.encode() + b"\r")
                sent_user = True
        raise TcError("never reached the HiPer>> prompt")

    def _wait_quiet_banner(self, secs):
        """True once any bytes have arrived (left unread for _login)."""
        deadline = time.time() + secs
        while time.time() < deadline:
            chunk = self.transport.read_available()
            if chunk:
                self._pushback = chunk
                return True
            time.sleep(0.05)
        return False

    def _exec(self, command, timeout=30):
        self.transport.read_available()
        self.transport.write(command.encode() + b"\r")
        prompt = self._prompt
        text = self._read_until(
            lambda t: t.rstrip().endswith(prompt) or QUESTION_RE.search(t[-120:]),
            timeout)
        if not text.rstrip().endswith(prompt):
            # an unexpected confirmation: decline it, then report
            self.transport.write(b"n\r")
            self._read_until(lambda t: t.rstrip().endswith(prompt), 15)
            raise TcError(f"'{command}' asked for confirmation; declined. "
                          "Run it from the console if you really mean it.")
        return clean_output(text, command, prompt)

    # ---------- public ----------

    def run(self, command, timeout=30):
        with self.lock:
            self.ensure_connected()
            try:
                return self._exec(command, timeout)
            except (ConnectionError, OSError):
                self.connect()
                return self._exec(command, timeout)

    def apply_config(self, lines, timeout=20):
        """Send each line; the ARC is silent on success, so any line whose
        output carries an ERROR/Invalid marker counts as failed."""
        results, errors = [], []
        with self.lock:
            self.ensure_connected()
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                if arc_blocked(line):
                    raise TcError(f"refusing to send '{line}' — destructive")
                out = self._exec(line, timeout)
                results.append({"command": line, "output": out})
                if ARC_ERROR_RE.search(out):
                    errors.append({"command": line, "output": out})
        return results, errors

    def save_config(self):
        out = self.run("save all", timeout=90)
        return not ARC_ERROR_RE.search(out)


def clean_output(text, command, prompt):
    """Strip the echoed command, the trailing prompt, pager residue and
    async event lines from a reply."""
    text = text.replace("\r", "")
    lines = text.split("\n")
    if lines and command and command in lines[0]:
        lines = lines[1:]
    if lines and lines[-1].strip().endswith(prompt):
        lines = lines[:-1]
    out = [re.sub(r"--\s*More\s*--", "", l, flags=re.I) for l in lines
           if not EVENT_RE.match(l)]
    return "\n".join(out).strip("\n")


# ---------- HiPer ARC output parsers ----------

_CONN_RE = re.compile(
    r"^\s*((?:slot|SLOT):\d+/(?:mod|MOD):\d+|\S+:\S+)\s+(.*?)\s+"
    r"(\d{2}-[A-Za-z]{3}-\d{4})\s+(\d{1,2}:\d{2}:\d{1,2})\s*$")


def parse_connections(text):
    """`list connections` -> [{ifname, slot, mod, user, type, dll, start}]

    Middle columns are User / Type / DLL; an unauthenticated line has no
    user, so the date/time is anchored at the end and the middle split.
    """
    rows = []
    for line in (text or "").splitlines():
        m = _CONN_RE.match(line)
        if not m:
            continue
        mid = m.group(2).split()
        user, typ, dll = (mid + [None, None, None])[:3] if len(mid) >= 3 \
            else (None, *(mid + [None, None])[:2])
        sm = re.match(r"(?i)slot:(\d+)/mod:(\d+)", m.group(1))
        rows.append({
            "ifname": m.group(1),
            "slot": int(sm.group(1)) if sm else None,
            "mod": int(sm.group(2)) if sm else None,
            "user": user, "type": typ, "dll": dll,
            "start": f"{m.group(3)} {m.group(4)}",
        })
    return rows


def parse_sessions(text):
    """`list sessions` -> [{name, conn_type, prot_type}]"""
    rows = []
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) == 3 and p[0] not in ("Name", "SESSIONS") \
                and p[1].upper() in ("LAN", "WAN", "UNKNOWN"):
            rows.append({"name": p[0], "conn_type": p[1], "prot_type": p[2]})
    return rows


_USER_RE = re.compile(
    r"^(\S+)\s+(\S+)(?:\s+\(D\))?\s+(\S+)(?:\s+\(D\))?\s+"
    r"(ACTIVE|INACTIVE|ENABLED|DISABLED)\s+(\S+)\s*$", re.I)


def parse_users(text):
    """`list users` -> [{name, login_service, network_service, status, types}]

    The Type column spills onto continuation lines (LOGIN / DIALOUT /
    MANAGE stacked under one user).
    """
    rows = []
    for line in (text or "").splitlines():
        if not line.strip() or line.strip() in ("USERS",):
            continue
        m = _USER_RE.match(line)
        if m and m.group(1) not in ("User",):
            rows.append({"name": m.group(1), "login_service": m.group(2),
                         "network_service": m.group(3),
                         "status": m.group(4).upper(),
                         "types": [m.group(5).upper()]})
        elif rows and re.match(r"^\s{20,}([A-Z_]+)\s*$", line):
            rows[-1]["types"].append(line.strip().upper())
    return rows


_CHASSIS_RE = re.compile(
    r"^\s*(\d+)\s+(YES|NO)\s+(.+?)\s+(\d+)\s+(STATIC|DYNAMIC)"
    r"(?:\s+(YES|NO))?\s*$", re.I)


def parse_chassis(text):
    """`list chassis` -> [{slot, owner, description, ports, type, empty}]"""
    rows = []
    for line in (text or "").splitlines():
        m = _CHASSIS_RE.match(line)
        if m:
            desc = m.group(3).strip()
            rows.append({"slot": int(m.group(1)),
                         "owner": m.group(2).upper() == "YES",
                         "description": desc, "ports": int(m.group(4)),
                         "type": m.group(5).upper(),
                         "empty": "EMPTY" in desc.upper()})
    return rows


def parse_interfaces(text):
    """`list interfaces` -> [{name, oper, admin}]"""
    rows = []
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) == 3 and p[1].lower() in ("up", "down", "testing", "dormant") \
                and p[2].lower() in ("up", "down", "testing"):
            rows.append({"name": p[0], "oper": p[1], "admin": p[2]})
    return rows


def parse_kv(text):
    """`show system` style 'Key:   value' blocks -> dict. A key with an
    empty value takes the next indented line (System Descriptor does)."""
    out, pending = {}, None
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        m = re.match(r"^\s*([A-Za-z][\w ()/.-]*?):\s*(.*)$", line)
        if m and not (pending and line.startswith("    ")
                      and ":" not in line.split()[0]):
            key, val = m.group(1).strip(), m.group(2).strip()
            out[key] = val
            pending = key if not val else None
        elif pending:
            out[pending] = line.strip()
            pending = None
    return out


def parse_table(text):
    """Generic fallback for list output we have no sample of (ip pools):
    header = first line with 2+ capitalised words, rows split on 2+
    spaces. Returns {columns, rows} so the UI can show it honestly."""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    hdr_i = next((i for i, l in enumerate(lines)
                  if len(re.findall(r"[A-Z][A-Za-z_]+", l)) >= 2
                  and len(re.split(r"\s{2,}", l.strip())) >= 2), None)
    if hdr_i is None:
        return {"columns": [], "rows": [], "raw": text}
    cols = re.split(r"\s{2,}", lines[hdr_i].strip())
    rows = []
    for l in lines[hdr_i + 1:]:
        if set(l.strip()) <= set("-= "):
            continue
        rows.append(re.split(r"\s{2,}", l.strip()))
    return {"columns": cols, "rows": rows, "raw": text}


# ---------- HiPer ARC command generators ----------

_NAME_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
_IP_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")
USER_TYPES = ("network", "login", "callback", "dialout", "manage")


def _name(n, what="user name"):
    n = (n or "").strip()
    if not _NAME_RE.match(n):
        raise ValidationError(f"{what} must be 1-64 letters, digits or ._@- "
                              f"(no spaces); got {n!r}")
    return n


def _password(p):
    p = p or ""
    if not 1 <= len(p) <= 127 or re.search(r"[\s\"']", p):
        raise ValidationError("password must be 1-127 characters with no "
                              "spaces or quotes")
    return p


def user_commands(action, name, password=None, types=None):
    """Dial-in user table changes. action: add | delete | enable | disable
    | password | disconnect."""
    name = _name(name)
    if name.lower() == "adm" and action in ("delete", "disable"):
        raise ValidationError("refusing to delete/disable adm — that is the "
                              "management login; add another manage user "
                              "first and do it from the console")
    if action == "add":
        types = types or ["network"]
        bad = [t for t in types if t not in USER_TYPES]
        if bad:
            raise ValidationError(f"unknown user type(s) {bad}")
        return [f"add user {name} password {_password(password)} "
                f"type {','.join(types)}"]
    if action == "password":
        return [f"set user {name} password {_password(password)}"]
    if action in ("delete", "enable", "disable", "disconnect"):
        return [f"{action} user {name}"]
    raise ValidationError(f"unknown user action {action!r}")


def pool_commands(action, name, start=None, size=None):
    """IP address pool for dial-in users. Uses the plain-address form of
    initial_pool_address — the only form shown in a worked example."""
    name = _name(name, "pool name")
    if action == "delete":
        return [f"delete ip pool {name}"]
    if action != "add":
        raise ValidationError(f"unknown pool action {action!r}")
    start = (start or "").strip()
    if not _IP_RE.match(start) or not all(0 <= int(o) <= 255
                                          for o in start.split(".")):
        raise ValidationError(f"pool start {start!r} is not an IPv4 address")
    size = int(size or 0)
    if not 1 <= size <= 4096:
        raise ValidationError("pool size must be 1-4096")
    return [f"add ip pool {name} initial_pool_address {start} size {size}"]


def hangup_command(slot, mod):
    """Drop the call on one modem; the port stays enabled."""
    slot, mod = int(slot), int(mod)
    if not (1 <= slot <= 16 and 1 <= mod <= 32):
        raise ValidationError("slot 1-16, modem 1-32")
    return [f"hangup interface slot:{slot}/mod:{mod}"]


# =====================================================================
# NMC over SNMPv1 (net-snmp CLI)
# =====================================================================

E = "1.3.6.1.4.1.429.1"
OID = {
    # chassis
    "chassis_type": f"{E}.1.3.1.0",
    "chassis_descr": f"{E}.1.3.2.0",
    "chassis_display": f"{E}.1.3.3.0",
    "slot_type": f"{E}.1.1.1.1.2",
    "slot_descr": f"{E}.1.1.1.1.4",
    "slot_hwver": f"{E}.1.1.1.1.5",
    "slot_serial": f"{E}.1.1.1.1.6",
    "ent_type": f"{E}.1.2.1.1.2",
    "ent_descr": f"{E}.1.2.1.1.3",
    "ent_swver": f"{E}.1.2.1.1.4",
    "ent_oper": f"{E}.1.2.1.1.5",
    "psu_descr": f"{E}.1.4.1.1.2",
    "psu_status": f"{E}.1.4.1.1.3",
    "env_sensor": f"{E}.1.5.1.1.2",
    "env_status": f"{E}.1.5.1.1.3",
    "nmc_status": f"{E}.2.2.1.0",
    "nmc_temp": f"{E}.2.2.5.0",
    "nmc_swver": f"{E}.2.2.9.0",
    # per-modem call status (index = entity = 1000*slot + channel)
    "mdm_status": f"{E}.6.9.1.1.2",
    "mdm_dnis": f"{E}.6.9.1.1.4",
    "mdm_ani": f"{E}.6.9.1.1.5",
    "mdm_disc": f"{E}.6.9.1.1.8",
    "mdm_tx": f"{E}.6.9.1.1.12",
    "mdm_rx": f"{E}.6.9.1.1.13",
    "mdm_mod": f"{E}.6.9.1.1.14",
    "mdm_user": f"{E}.6.9.1.1.38",
    "mdm_dur": f"{E}.6.9.1.1.39",
    "mdm_span": f"{E}.6.9.1.1.43",
    "mdm_bchan": f"{E}.6.9.1.1.44",
    # HiPer DSP timeslots (index = span entity . timeslot)
    "ds0_status": f"{E}.28.2.1.3",
    "ds0_chan": f"{E}.28.2.1.4",
    # commands
    "mdm_cmd": f"{E}.6.12.1.1.4",
    "mdm_force": f"{E}.6.12.1.1.5",
    "ds0_cmd": f"{E}.28.3.1.4",
    "ds0_force": f"{E}.28.3.1.5",
    "nmc_cmd": f"{E}.2.4.3.0",
}

ONLINE = {"onlineOriginate", "onlineAnswer", "onlineModemOnHold"}
TRANSIENT = {"offHook", "dialing", "ringing", "ringRcvd", "linkNegotiation"}


def parse_snmp(text):
    """net-snmp `-On -Oq` output -> {oid: value}. Strings arrive quoted
    with \\" escapes and may wrap onto continuation lines."""
    out, last = {}, None
    for line in (text or "").splitlines():
        m = re.match(r"^(\.?\d[\d.]*)\s?(.*)$", line)
        if m and line.startswith("."):
            last = m.group(1).lstrip(".")
            out[last] = _unquote(m.group(2))
        elif last is not None and line.strip():
            out[last] = (out[last] + "\n" + line).strip()
    return out


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        return v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v


def _num(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class NmcClient:
    def __init__(self, host, community="public", write_community="private",
                 timeout=2, retries=1):
        if not host:
            raise TcError("no NMC address configured")
        self.host = host
        self.community = community or "public"
        self.write_community = write_community or "private"
        self.timeout = timeout
        self.retries = retries

    def _cmd(self, tool, community, args, wait):
        cmd = [tool, "-m", "", "-v1", "-c", community, "-On", "-Oq", "-Oe",
               "-Ot", "-t", str(self.timeout), "-r", str(self.retries)]
        if tool == "snmpwalk":
            cmd.append("-Cc")      # tolerate non-increasing OIDs (old agents)
        cmd += [self.host] + args
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=wait, errors="replace")
        except FileNotFoundError:
            raise TcError(f"{tool} not installed (net-snmp)")
        except subprocess.TimeoutExpired:
            raise TcError(f"NMC {self.host} not answering")
        err = (p.stderr or "") + (p.stdout if "Error in packet" in p.stdout
                                  else "")
        if "Timeout" in err or "No Response" in err:
            raise TcError(f"NMC {self.host}: no SNMP response — check the "
                          "address and community string")
        return p.stdout, err

    def walk(self, oid, wait=60):
        """-> {index_suffix: value} for everything under oid."""
        out, err = self._cmd("snmpwalk", self.community, [oid], wait)
        res = {}
        for k, v in parse_snmp(out).items():
            if k.startswith(oid + "."):
                res[k[len(oid) + 1:]] = v
        return res

    def get(self, oids, wait=20):
        """-> {oid: value}; missing objects come back as None."""
        out, err = self._cmd("snmpget", self.community, list(oids), wait)
        vals = parse_snmp(out)
        return {o: vals.get(o) for o in oids}

    def set(self, varbinds, wait=20):
        """varbinds: [(oid, 'i'|'s'|'a', value)] in ONE PDU — the NMC
        command tables need Function and Force in the same request."""
        args = []
        for oid, typ, val in varbinds:
            args += [oid, typ, str(val)]
        out, err = self._cmd("snmpset", self.write_community, args, wait)
        if "Error in packet" in err or "Reason:" in err:
            raise TcError("NMC refused the SET: "
                          + " ".join(err.split())[:200]
                          + " (write community wrong, or object read-only)")
        return parse_snmp(out)


# The MIB's own names for the HiPer family are misleading ("Netserver2"
# is the HiPer ARC), so the cards on this chassis get their marketing names.
FRIENDLY_MODULES = {
    3: "Network Management Card", 28: "Network Management Card",
    50: "HiPer NMC", 66: "HiPer NMC II",
    51: "HiPer DSP (24 ch)", 52: "HiPer DSP (30 ch)", 64: "HiPer DSP",
    53: "HiPer ARC", 63: "HiPer ARC",
    2105: "HiPer DSP T1 NIC", 2106: "HiPer DSP E1 NIC (120Ω)",
    2107: "HiPer DSP E1 NIC (75Ω)",
}


def _module_name(type_oid):
    """uchasSlotModuleType OID -> friendly card name."""
    tail = str(type_oid or "").lstrip(".")
    base = f"{E}.1.6.2."
    if tail.startswith(base):
        n = _num(tail[len(base):])
        if n in FRIENDLY_MODULES:
            return FRIENDLY_MODULES[n]
        raw = M.KNOWN_MODULES.get(n)
        if raw:
            return _pretty(raw)
    return None


def _pretty(mibname):
    s = re.sub(r"^uchas", "", mibname)
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s)
    return (s.replace("Hiper", "HiPer").replace("Nac", "NAC")
             .replace("Nic", "NIC"))


def inventory(nmc):
    """Slots, entities, power, fans/temperature, NMC health."""
    slots = {}
    for col, key in (("slot_descr", "descr"), ("slot_type", "type_oid"),
                     ("slot_hwver", "hw_version"), ("slot_serial", "serial")):
        for idx, v in nmc.walk(OID[col]).items():
            s = _num(idx)
            if s is not None:
                slots.setdefault(s, {"slot": s})[key] = v
    for s in slots.values():
        s["card"] = _module_name(s.get("type_oid")) or s.get("descr")
        s["side"] = "rear NIC" if s["slot"] > 20 else "front NAC"
        s["nac_slot"] = s["slot"] - 20 if s["slot"] > 20 else s["slot"]

    entities = {}
    for col, key in (("ent_descr", "descr"), ("ent_swver", "sw_version"),
                     ("ent_oper", "oper"), ("ent_type", "type_oid")):
        for idx, v in nmc.walk(OID[col]).items():
            ei = _num(idx)
            if ei is not None:
                entities.setdefault(ei, {"entity": ei})[key] = v
    for e in entities.values():
        e["slot"], e["index"] = divmod(e["entity"], 1000)
        e["oper_name"] = M.ENTITY_OPER.get(_num(e.get("oper")), str(e.get("oper")))
        tail = str(e.get("type_oid", "")).lstrip(".")
        base = f"{E}.1.6.3."
        e["kind"] = _pretty(M.KNOWN_ENTITIES.get(
            _num(tail[len(base):]) if tail.startswith(base) else None, "")) or None
        # card-level entity carries the software version for the slot
        if e["index"] == 0 and e["slot"] in slots:
            slots[e["slot"]]["sw_version"] = e.get("sw_version")
            slots[e["slot"]]["oper"] = e["oper_name"]

    psu_descr = nmc.walk(OID["psu_descr"])
    psus = [{"index": _num(i),
             "descr": psu_descr.get(i) or ("left" if i == "1" else "right"),
             "status": M.PSU_STATUS.get(_num(st), str(st))}
            for i, st in sorted(nmc.walk(OID["psu_status"]).items())]
    env = []
    sensors = nmc.walk(OID["env_sensor"])
    for i, st in sorted(nmc.walk(OID["env_status"]).items()):
        env.append({"index": _num(i),
                    "sensor": sensors.get(i) or ("fan" if i == "1" else
                                                 "NMC temperature"),
                    "status": M.ENV_STATUS.get(_num(st), str(st))})
    scal = nmc.get([OID["chassis_descr"], OID["chassis_display"],
                    OID["nmc_status"], OID["nmc_temp"], OID["nmc_swver"]])
    return {
        "chassis": {"descr": scal[OID["chassis_descr"]],
                    "display": scal[OID["chassis_display"]]},
        "nmc": {"status": {2: "ok", 3: "nonCriticalFailure"}.get(
                    _num(scal[OID["nmc_status"]]), scal[OID["nmc_status"]]),
                "temperature": scal[OID["nmc_temp"]],
                "software": scal[OID["nmc_swver"]]},
        "slots": [slots[k] for k in sorted(slots)],
        "entities": [entities[k] for k in sorted(entities)],
        "power": psus, "environment": env,
    }


def _rate(v):
    name = M.LINK_RATE.get(_num(v))
    if not name:
        return None
    m = re.match(r"bps(\d+)(K?)", name)
    if not m:
        return name
    n = int(m.group(1)) * (1000 if m.group(2) else 1)
    return n


def modems(nmc):
    """Every modem channel's live state, keyed off the NMC's mdmCsTable."""
    cols = {}
    for key in ("mdm_status", "mdm_dnis", "mdm_ani", "mdm_disc", "mdm_tx",
                "mdm_rx", "mdm_mod", "mdm_user", "mdm_dur", "mdm_span",
                "mdm_bchan"):
        cols[key] = nmc.walk(OID[key])
    out = []
    for idx, st in cols["mdm_status"].items():
        ei = _num(idx)
        if ei is None:
            continue
        slot, chan = divmod(ei, 1000)
        status = M.MODEM_STATUS.get(_num(st), str(st))
        g = lambda k: cols[k].get(idx)
        out.append({
            "entity": ei, "slot": slot, "channel": chan,
            "status": status,
            "state": ("online" if status in ONLINE else
                      "busy" if status in TRANSIENT else
                      "idle" if status == "idle" else
                      "out" if status in ("lineBusiedOut", "modemDisabled")
                      else "fault" if status in ("failed", "notResponding")
                      else "other"),
            "user": g("mdm_user") or None,
            "calling": g("mdm_ani") or None,
            "dialed": g("mdm_dnis") or None,
            "rx_bps": _rate(g("mdm_rx")), "tx_bps": _rate(g("mdm_tx")),
            "modulation": M.MODULATION.get(_num(g("mdm_mod"))),
            "duration": g("mdm_dur") or None,
            "last_disconnect": M.DISCONNECT_REASON.get(_num(g("mdm_disc"))),
            "span": _num(g("mdm_span")), "bchannel": _num(g("mdm_bchan")),
        })
    out.sort(key=lambda m: (m["slot"], m["channel"]))
    return out


def timeslots(nmc):
    """HiPer DSP DS0 states, grouped by span entity."""
    status = nmc.walk(OID["ds0_status"])
    chan = nmc.walk(OID["ds0_chan"])
    spans = {}
    for idx, st in status.items():
        p = idx.split(".")
        if len(p) != 2:
            continue
        span, ts = int(p[0]), int(p[1])
        name = M.DS0_STATUS.get(_num(st), str(st))
        spans.setdefault(span, []).append({
            "ts": ts, "status": name, "modem_channel": _num(chan.get(idx)),
            "busy": name in ("connectedIn", "connectedOut", "dialingIn",
                             "dialingOut"),
            "out": name.startswith(("ds0OutOf", "ds0LclOutOf", "ds0Receiving")),
            "dchan": name == "ds0IsDchan"})
    return [{"span_entity": s, "slot": s // 1000,
             "timeslots": sorted(v, key=lambda x: x["ts"])}
            for s, v in sorted(spans.items())]


# ---------- NMC commands (each one SET PDU, Function + Force together) ----------

def modem_reset(nmc, slot, channel):
    ei = int(slot) * 1000 + int(channel)
    return nmc.set([(f"{OID['mdm_cmd']}.{ei}", "i", 2),      # softwareReset
                    (f"{OID['mdm_force']}.{ei}", "i", 1)])   # force (live call)


DS0_ACTIONS = {"in_service": 4, "soft_busy": 5, "hard_busy": 6}


def ds0_command(nmc, span_entity, ts, action):
    if action not in DS0_ACTIONS:
        raise ValidationError(f"unknown timeslot action {action!r}")
    idx = f"{int(span_entity)}.{int(ts)}"
    vb = [(f"{OID['ds0_cmd']}.{idx}", "i", DS0_ACTIONS[action])]
    if action == "hard_busy":
        vb.append((f"{OID['ds0_force']}.{idx}", "i", 1))
    return nmc.set(vb)


def nmc_save(nmc):
    return nmc.set([(OID["nmc_cmd"], "i", 2)])                # saveToNvram
