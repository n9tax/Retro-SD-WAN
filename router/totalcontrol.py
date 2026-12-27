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
quoted on the usr-tc mailing list, and the NMC 8.7.3 MIB set, corrected
against a real chassis (ARC 5.3.3, HiPer NMC, three HiPer DSPs).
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
ARC_ERROR_RE = re.compile(r"(?im)^\s*(ERROR\b|CLI - |Invalid|Unknown command|"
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
        self.closed = False         # the app is stopping: stay logged out

    @property
    def connected(self):
        return self.transport is not None

    def describe(self):
        return self.transport.describe() if self.transport else "disconnected"

    def connect(self, kind=None):
        with self.lock:
            if self.closed:
                raise TcError("the app is shutting down")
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


def parse_users(text):
    """`list users` -> [{name, login_service, network_service, status, types}]

    Either service can be blank and "(D)" (the default) can follow it, so the
    fields are cut where the heading says they start. The Type column spills
    onto continuation lines (LOGIN / MANAGE stacked under one user). Status:
    ACTIVE = signed in now, INACTIVE = enabled, DISABLE = can't sign in.
    """
    rows, cut = [], None
    for line in (text or "").splitlines():
        if line.startswith("User Name"):
            cut = [m.start() for m in re.finditer(r"User Name|Service|Status|Type", line)]
            continue
        if not line.strip() or not cut or len(cut) != 5:
            continue
        f = [line[i:j].replace("(D)", "").strip()
             for i, j in zip(cut, cut[1:] + [None])]
        if not line[0].isspace():
            rows.append({"name": f[0], "login_service": f[1], "network_service": f[2],
                         "status": f[3].upper(), "disabled": f[3].upper().startswith("DISABLE"),
                         "types": [f[4].upper()] if f[4] else []})
        elif rows and re.fullmatch(r"\s+[A-Z_]+\s*", line):
            rows[-1]["types"].append(line.strip())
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
    words = lines[hdr_i].split()
    for l in lines[hdr_i + 1:]:
        if set(l.strip()) <= set("-= "):
            continue
        # headings can sit one space apart ("Size InUse State")
        if len(l.split()) == len(words):
            cols = words
        rows.append(l.split() if cols is words else re.split(r"\s{2,}", l.strip()))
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
    "card_cmd": f"{E}.26.3.1.1.4",        # HiPer DSP: save, restore, refresh templates
    "hw_cmd": f"{E}.1.7.1.1.4",           # index = slot: restart a card
    "hw_force": f"{E}.1.7.1.1.5",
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
    46: "HiPer DSP (24 ch)", 47: "HiPer DSP (30 ch)", 48: "HiPer ARC",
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


SENSORS = {f"{E}.1.6.4.2": "temperature", f"{E}.1.6.4.3": "fans"}


def _sensor_name(v, i):
    """The sensor column holds a type OID, not a name."""
    return SENSORS.get(str(v or "").lstrip("."), f"sensor {i}")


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
                    "sensor": _sensor_name(sensors.get(i), i),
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
    m = re.match(r"bps(\d+)(K?)", M.LINK_RATE.get(_num(v)) or "")
    return int(m.group(1)) * (1000 if m.group(2) else 1) if m else None


MODEM_COLS = ("mdm_status", "mdm_dnis", "mdm_ani", "mdm_disc", "mdm_tx", "mdm_rx",
              "mdm_mod", "mdm_user", "mdm_dur", "mdm_span", "mdm_bchan")


def modem_row(ei, v):
    """One modem's NMC values ({column: value}) -> what the page shows."""
    status = M.MODEM_STATUS.get(_num(v.get("mdm_status")), str(v.get("mdm_status")))
    online = status in ONLINE
    slot, chan = divmod(ei, 1000)
    return {
        "entity": ei, "slot": slot, "channel": chan, "status": status,
        "state": ("online" if online else
                  "busy" if status in TRANSIENT else
                  "idle" if status == "idle" else
                  "out" if status in ("lineBusiedOut", "modemDisabled")
                  else "fault" if status in ("failed", "notResponding")
                  else "other"),
        "user": v.get("mdm_user") or None,
        "calling": v.get("mdm_ani") or None,
        "dialed": v.get("mdm_dnis") or None,
        "rx_bps": _rate(v.get("mdm_rx")), "tx_bps": _rate(v.get("mdm_tx")),
        "modulation": M.MODULATION.get(_num(v.get("mdm_mod"))) if online else None,
        "duration": (str(v.get("mdm_dur") or "").strip() or None) if online else None,
        "last_disconnect": M.DISCONNECT_REASON.get(_num(v.get("mdm_disc"))),
        "span": _num(v.get("mdm_span")), "bchannel": _num(v.get("mdm_bchan")),
    }


def timeslot_row(ts, status, chan):
    name = M.DS0_STATUS.get(_num(status), str(status))
    chan = _num(chan)
    return {"ts": ts, "status": name, "modem_channel": chan if chan and chan < 255 else None,
            "busy": name in ("connectedIn", "connectedOut", "dialingIn", "dialingOut"),
            "out": name.startswith(("ds0OutOf", "ds0LclOutOf", "ds0Receiving")),
            "dchan": name == "ds0IsDchan"}


class ModemWatch:
    """Reads modems and timeslots in the background while somebody looks.

    The NMC asks the modem card about one modem at a time, about 0.1 s each
    and never two at once, but all of a modem's fields come together. So: one
    request per modem, and those in a call are read again in between.
    """
    KEEP = 40          # seconds without a look before it stops
    HOT_EVERY = 3

    def __init__(self, nmc):
        self.nmc = nmc
        self.lock = threading.Lock()
        self.rows, self.slots = {}, {}         # entity -> row, (span, ts) -> row
        self.ids, self.span_ids = [], []
        self.read_at, self.hot = {}, set()
        self.recheck = set()                   # (span, ts) to read again soon
        self.unsure = set()                    # (span, ts) that answered "other" once
        self.seen = 0
        self.error = None
        self.thread = None
        self.paused = False                    # while the NMC saves: polling slows that down

    def view(self, hot=()):
        """What is known now. hot: entities to read first."""
        with self.lock:
            self.seen = time.time()
            self.hot |= set(hot)
            if not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self._loop, daemon=True)
                self.thread.start()
            spans = {}
            for (span, ts), r in sorted(self.slots.items()):
                spans.setdefault(span, []).append(r)
            return {"modems": [self.rows[k] for k in sorted(self.rows)],
                    "spans": [{"span_entity": s, "slot": s // 1000, "timeslots": v}
                              for s, v in spans.items()],
                    "total": len(self.ids), "nmc_error": self.error}

    def _loop(self):
        while time.time() - self.seen < self.KEEP:
            try:
                self._sweep()
                self.error = None
            except TcError as e:
                self.error = str(e)
                time.sleep(5)
            except Exception as e:             # a surprise must not end the readings
                self.error = f"unexpected answer from the NMC: {e}"
                time.sleep(5)

    def _discover(self):
        ids, spans = [], []
        base = f"{E}.1.6.3."
        for idx, v in self.nmc.walk(OID["ent_type"]).items():
            ei, tail = _num(idx), str(v).lstrip(".")
            kind = M.KNOWN_ENTITIES.get(_num(tail[len(base):]) if tail.startswith(base) else None, "")
            if ei is None or not ei % 1000:
                continue
            if "Modem" in kind:
                ids.append(ei)
            elif "DS1" in kind:
                spans.append(ei)
        if not ids:
            raise TcError("the NMC lists no modems")
        with self.lock:
            self.ids, self.span_ids = sorted(ids), sorted(spans)
            self.rows = {k: v for k, v in self.rows.items() if k in ids}
            self.slots = {k: v for k, v in self.slots.items() if k[0] in spans}

    def _modem(self, ei):
        got = self.nmc.get([f"{OID[c]}.{ei}" for c in MODEM_COLS])
        v = {c: got.get(f"{OID[c]}.{ei}") for c in MODEM_COLS}
        self.read_at[ei] = time.time()
        if v["mdm_status"] is None:
            return
        row = modem_row(ei, v)
        with self.lock:
            old, self.rows[ei] = self.rows.get(ei), row
            (self.hot.add if row["state"] in ("online", "busy") else self.hot.discard)(ei)
            if old and old["state"] != row["state"]:       # its timeslot changed too
                for r in (old, row):
                    if r["span"] and r["bchannel"]:
                        self.recheck.add((r["slot"] * 1000 + 24 + r["span"], r["bchannel"]))

    def _timeslots(self, span, first):
        """Four timeslots in one request."""
        ts = range(first, first + 4)
        got = self.nmc.get([f"{OID[c]}.{span}.{t}" for t in ts for c in ("ds0_status", "ds0_chan")])
        with self.lock:
            for t in ts:
                st = got.get(f"{OID['ds0_status']}.{span}.{t}")
                if st is None:
                    continue
                if _num(st) == 1 and (span, t) not in self.unsure:
                    self.unsure.add((span, t))         # "other": it hasn't asked the card yet
                    self.recheck.add((span, t))
                    continue
                self.unsure.discard((span, t))
                row = self.slots[span, t] = timeslot_row(t, st, got.get(f"{OID['ds0_chan']}.{span}.{t}"))
                if row["busy"] and row["modem_channel"]:   # a call: look at its modem now
                    self.hot.add(span // 1000 * 1000 + row["modem_channel"])

    def modem_changed(self, slot, channel):
        with self.lock:
            self.hot.add(slot * 1000 + channel)
            self.read_at.pop(slot * 1000 + channel, None)

    def timeslot_changed(self, span, ts):
        with self.lock:
            self.recheck.add((span, ts))

    def _hot(self):
        """What is in a call or was just touched, in between the round."""
        while self.paused:
            time.sleep(0.2)
        with self.lock:
            hot = sorted(self.hot)
            again, self.recheck = self.recheck, set()
        for ei in hot:
            if ei in self.ids and time.time() - self.read_at.get(ei, 0) > self.HOT_EVERY:
                self._modem(ei)
        for span, first in {(s, (t - 1) // 4 * 4 + 1) for s, t in again}:
            if span in self.span_ids:
                self._timeslots(span, first)

    def _watched(self):
        return time.time() - self.seen < self.KEEP

    def _sweep(self):
        self._discover()
        for ei in list(self.ids):
            if not self._watched():
                return
            self._hot()
            self._modem(ei)
        for span in self.span_ids:
            for first in range(1, 25, 4):
                if not self._watched():
                    return
                self._hot()
                self._timeslots(span, first)


# ---------- NMC commands (each one SET PDU, Function + Force together) ----------

CMD_CODE = {2: "unable", 6: "unrecognized command", 8: "slot empty",
            12: "no response from the card", 20: "unsupported command",
            22: "device disabled", 73: "software download pending"}


def _command(nmc, cmd, index, varbinds, wait=10):
    """SET, then wait for the outcome. The NMC says yes to the SET before the
    card has done anything; the result stands 3 columns on, a code after it."""
    table, col = OID[cmd].rsplit(".", 1) if index else OID[cmd][:-2].rsplit(".", 1)
    result, code = (f"{table}.{int(col) + n}.{index or 0}" for n in (3, 4))
    end = time.time() + wait
    try:
        nmc.set(varbinds)
    except TcError:                            # it refuses while one is still running
        if index or _num(nmc.get([result])[result]) != 3:
            raise                              # a save under way is as good as ours
    while True:
        try:
            got = nmc.get([result, code])
        except TcError:                        # it goes quiet while it writes its flash
            if time.time() > end:
                raise
            continue
        r = M.CMD_RESULT.get(_num(got[result]), "unknown")
        if r == "success":
            return
        if r not in ("inProgress", "none", "unknown") or time.time() > end:
            why = CMD_CODE.get(_num(got[code]), "")
            raise TcError(f"the card did not do it: {_words(r)}" + (f" ({why})" if why else ""))
        time.sleep(0.5)


def _words(camel):
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", camel.replace("unAble", "unable")).lower()


def modem_reset(nmc, slot, channel):
    ei = int(slot) * 1000 + int(channel)
    _command(nmc, "mdm_cmd", ei, [(f"{OID['mdm_cmd']}.{ei}", "i", 2),      # softwareReset
                                  (f"{OID['mdm_force']}.{ei}", "i", 1)])   # force (live call)


DS0_ACTIONS = {"in_service": 4, "soft_busy": 5, "hard_busy": 6}


def ds0_command(nmc, span_entity, ts, action):
    """-> a note when the card said yes but nothing shows, else None."""
    if action not in DS0_ACTIONS:
        raise ValidationError(f"unknown timeslot action {action!r}")
    idx = f"{int(span_entity)}.{int(ts)}"
    vb = [(f"{OID['ds0_cmd']}.{idx}", "i", DS0_ACTIONS[action])]
    if action == "hard_busy":
        vb.append((f"{OID['ds0_force']}.{idx}", "i", 1))
    _command(nmc, "ds0_cmd", idx, vb)
    oid, row = f"{OID['ds0_status']}.{idx}", None
    for _ in range(6):
        time.sleep(0.5)
        row = timeslot_row(int(ts), nmc.get([oid])[oid], None)
        if row["out"] == (action != "in_service"):
            return None
    if action == "soft_busy" and row["busy"]:
        return "in a call now; it goes out of service when the call ends"
    if action == "in_service":
        return f"accepted, but the card still reports it as {_words(row['status'])}"
    # A T1 set to NI-2 waits 120 s for the far end to answer (5ESS doesn't).
    # Restoring it meanwhile "works", and then it goes out after all.
    return ("accepted, but it can take 2 minutes to go out of service on this T1. "
            "Wait until it shows before putting it back")


def nmc_save(nmc):
    _command(nmc, "nmc_cmd", None, [(OID["nmc_cmd"], "i", 2)], wait=120)     # saveToNvram takes 40-60 s
