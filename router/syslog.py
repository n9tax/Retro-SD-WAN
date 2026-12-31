"""The log server: everything the gear has to say, in one place (syslog, UDP 514).

parse()   one packet -> level, code, text. Cisco, plain BSD (UniFi, Linux, the
          HiPer ARC) and RFC 5424.
Log       data/syslog.sqlite. Messages go when they're older than `days` or when
          the file passes `max_mb`, whichever comes first, oldest first.
Server    listens, and writes twice a second in one go, so a router with
          `debug` on can't wear out the disk.
plan()    the commands that point a router or switch here.

The time kept is the time a message came in: half the old gear has no idea what
day it is. No Flask in here."""
import os
import re
import socket
import sqlite3
import threading
import time
from collections import Counter

from router.aaa import _interface, _said
from router.generate import ValidationError

PORT = 514
LONGEST = 2000                   # characters kept of one message
WAITING = 20000                  # messages held until the next write; more are counted as lost

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, t REAL NOT NULL, ip TEXT NOT NULL, host TEXT NOT NULL,
  level INTEGER NOT NULL, code TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_time ON messages (t);
CREATE INDEX IF NOT EXISTS by_sender ON messages (ip, t, level);
"""

# ---------- one packet ----------

_PRI = re.compile(r"^<(\d{1,3})>")
_CISCO = re.compile(r"(?:^|\s)%([A-Z][A-Z0-9_]*(?:-[A-Z0-9_]+)*)-([0-7])-([A-Z0-9_]+): ?(.*)", re.S)
_TIME = (r"[*.]?(?:\d{4} )?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +\d{1,2}(?: \d{4})? "
         r"\d{1,2}:\d\d:\d\d(?:\.\d+)?(?: [AP]M)?(?: [A-Z]{2,5}(?=:))?")
_UPTIME = r"(?:\d+[ywdh]\d+[wdh]|\d+:\d\d:\d\d)"                   # service timestamps ... uptime
_IOS_HEAD = re.compile(rf"^(?:\d+: )?(?:(?P<host>[A-Za-z][\w.-]*): )?(?:\d+: )?(?:(?:{_TIME}|{_UPTIME}): )")
_NO_TIME = re.compile(r"^(?:\d+)?: (?:(?P<host>[A-Za-z][\w.-]*): )?")
_BSD_HEAD = re.compile(rf"^{_TIME} (?P<host>[\w.:-]+) (?P<rest>.*)$", re.S)
_TAG = re.compile(r"^([\w./()-]{1,48})(?:\[\d+\])*: ?(.*)$", re.S)
_UNIFI = re.compile(r"^[0-9a-f]{12},\S+: (?:: )?")                  # serial number, model and firmware
_ARC = re.compile(r'^At [\d:]{5,8}, Facility "([^"]*)", Level "[^"]*":: ?(.*)$', re.S)
_RFC5424 = re.compile(r"^1 \S+ (\S+) (\S+) \S+ (\S+) (?:-|(?:\[(?:[^\]\\]|\\.)*\])+) ?(.*)$", re.S)


def parse(data):
    """bytes -> {level 0-7, code, host, text}"""
    s = data[:8192].decode("utf-8", "replace").lstrip("\ufeff")
    s = "".join(c if c.isprintable() else " " for c in s).strip()
    m = _PRI.match(s)
    level = int(m[1]) % 8 if m and int(m[1]) < 192 else 5
    s = s[m.end():].lstrip() if m else s
    host, code = "", ""
    c = _CISCO.search(s)
    if c:
        head = _IOS_HEAD.match(s) or _NO_TIME.match(s)
        host = (head and head["host"]) or ""
        code, level, text = f"{c[1]}-{c[2]}-{c[3]}", int(c[2]), c[4]
    elif n := _RFC5424.match(s):
        host, code = (("" if x == "-" else x) for x in (n[1], n[2]))
        text = n[4].lstrip("\ufeff")
    elif n := _IOS_HEAD.match(s):                                   # debug output has no %code
        host, text = n["host"] or "", s[n.end():]
    elif n := _BSD_HEAD.match(s):
        host, text = n["host"], n["rest"].removeprefix(n["host"] + " ")
        text = _UNIFI.sub("", text)
        for _ in range(2):                                          # "syslog: cfgmtd[227]: ...", "mcad: mcad[5]: ..."
            if (t := _TAG.match(text)) and code in ("", "syslog", t[1]):
                code, text = t[1], t[2]
    elif n := _ARC.match(s):                                        # HiPer ARC
        code, text = n[1], n[2]
    else:
        text = s
    return {"level": level, "code": code[:60], "host": host[:60], "text": text.strip()[:LONGEST]}


# ---------- the store ----------

def _like(word):
    return "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"


class Log:
    def __init__(self, path, days=30, max_mb=2000):
        self.path, self.days, self.max_mb = path, days, max_mb
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        os.chmod(path, 0o600)
        self.tidied = 0.0

    def add(self, rows):
        """rows: [(t, ip, host, level, code, text)]"""
        with self.lock, self.db:
            self.db.executemany("INSERT INTO messages (t, ip, host, level, code, text) VALUES (?,?,?,?,?,?)", rows)

    def _read(self, sql, args=()):
        """On a connection of its own, so a slow search doesn't hold up the writing."""
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def size_mb(self):
        with self.lock:
            pages, free, size = (self.db.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "freelist_count", "page_size"))
        return (pages - free) * size / 1e6

    def tidy(self, force=False):
        """Throw away what's too old or too much (looks every 5 minutes)."""
        if not force and time.time() - self.tidied < 300:
            return
        self.tidied = time.time()
        with self.lock, self.db:
            self.db.execute("DELETE FROM messages WHERE t < ?", (time.time() - self.days * 86400,))
        for _ in range(60):
            if self.size_mb() <= self.max_mb:
                break
            with self.lock, self.db:
                self.db.execute("DELETE FROM messages WHERE id IN (SELECT id FROM messages ORDER BY id LIMIT "
                                "(SELECT count(*) / 20 + 1 FROM messages))")

    def find(self, ips=None, level=7, words="", hours=0, before=0, after=0, limit=200):
        """Newest first. after: only what came in since that id (oldest of those
        first in line, so none is skipped when there are more than `limit`)."""
        where, args = ["level <= ?"], [level]
        if ips is not None:
            where.append(f"ip IN ({','.join('?' * len(ips))})")
            args += ips
        for w in words.split()[:8]:
            where.append(r"(text LIKE ? ESCAPE '\' OR code LIKE ? ESCAPE '\' OR host LIKE ? ESCAPE '\' OR ip LIKE ? ESCAPE '\')")
            args += [_like(w)] * 4
        if hours:
            where.append("t >= ?")
            args.append(time.time() - hours * 3600)
        if before:
            where.append("id < ?")
            args.append(before)
        if after:
            where.append("id > ?")
            args.append(after)
        rows = self._read(f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY id {'ASC' if after else 'DESC'} LIMIT ?",
                          args + [limit])
        return rows[::-1] if after else rows

    def senders(self):
        """-> {ip: {last, host, day, bad}}: messages in the last 24 hours, and how many were errors or worse"""
        # hops from address to address in the index: a plain GROUP BY reads every message
        rows = self._read("""
            WITH RECURSIVE who(ip) AS (
              SELECT min(ip) FROM messages
              UNION ALL SELECT (SELECT min(ip) FROM messages WHERE ip > who.ip) FROM who WHERE who.ip IS NOT NULL)
            SELECT ip, (SELECT max(t) FROM messages m WHERE m.ip = who.ip) last,
              (SELECT host FROM messages m WHERE m.ip = who.ip ORDER BY t DESC LIMIT 1) host,
              (SELECT count(*) FROM messages m WHERE m.ip = who.ip AND t >= :day) day,
              (SELECT total(level <= 3) FROM messages m WHERE m.ip = who.ip AND t >= :day) bad
            FROM who WHERE ip IS NOT NULL""", {"day": time.time() - 86400})
        return {r.pop("ip"): {**r, "bad": int(r["bad"])} for r in rows}


# ---------- the server ----------

class Server:
    def __init__(self, log, port=PORT, host="0.0.0.0"):
        self.log, self.port, self.host = log, port, host
        self.sock = self.error = None
        self.threads, self.queue, self.lost = [], [], 0
        self.heard = {}                          # ip -> when, also before it is on disk
        self.lock = threading.Lock()

    @property
    def running(self):
        return self.sock is not None

    def start(self):
        if self.sock:
            return
        self.error = None
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)      # room for a burst
            s.bind((self.host, self.port))
        except OSError as e:
            s.close()
            self.error = f"port {self.port}: {e.strerror}"
            if isinstance(e, PermissionError):
                self.error += " (run the installer once more, it gives the service that right)"
            return
        s.settimeout(0.5)
        self.sock = s
        self.threads = [threading.Thread(target=f, args=(s,), daemon=True) for f in (self._listen, self._write)]
        for t in self.threads:
            t.start()

    def stop(self):
        s, self.sock = self.sock, None
        if s:
            s.close()
            for t in self.threads:               # the last messages go to disk
                t.join(3)

    def _listen(self, s):
        while self.sock is s:
            try:
                data, (ip, _) = s.recvfrom(65535)
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                m = parse(data)
            except Exception as e:               # one odd packet must not end the service
                print(f"[logs] can't read a message from {ip}: {e!r}", flush=True)
                continue
            now = time.time()
            with self.lock:
                if len(self.heard) < 1000 or ip in self.heard:
                    self.heard[ip] = now
                if len(self.queue) >= WAITING:
                    self.lost += 1
                else:
                    self.queue.append((now, ip, m["host"], m["level"], m["code"], m["text"]))

    def _write(self, s):
        while True:
            last = self.sock is not s
            with self.lock:
                rows, self.queue = self.queue, []
            try:
                if rows:
                    self.log.add(rows)
                self.log.tidy()
            except sqlite3.Error as e:           # a full disk: say so, keep listening
                self.error = f"can't store messages: {e}"
                print(f"[logs] {self.error}", flush=True)
                time.sleep(5)
            else:
                self.error = None
            if last:
                return
            time.sleep(0.5)

    def wait_for(self, ip, since, seconds):
        """Did that address say something since then?"""
        end = time.time() + seconds
        while time.time() < end:
            if self.heard.get(ip, 0) >= since:
                return True
            time.sleep(0.2)
        return False


# ---------- pointing the gear here ----------

_SENDS = re.compile(r"(?m)^logging (?:host \S+[^\n]*|\d{1,3}(?:\.\d{1,3}){3}[^\n]*)$")


def sends_to(running):
    """The addresses a running-config sends its log to."""
    return [re.sub(r"^logging (host )?", "", l).split()[0] for l in _SENDS.findall(running.replace("\r", ""))]


def unsaved(running, startup):
    """The lines a save would add to or drop from the saved config, leaving out
    what differs by itself: comments, the clock's fine-tuning, certificates."""
    def lines(text):
        text = re.sub(r"(?m)^crypto pki certificate chain .*\n(?: .*\n|\s*quit\s*\n|\t.*\n)*", "", text.replace("\r", ""))
        return Counter(l.rstrip() for l in text.splitlines() if l.strip() and
                       not re.match(r"!|Building config|Current config|Using \d|ntp clock-period|end$", l))
    a, b = lines(startup), lines(running)
    return list((b - a).elements()) + ["no " + l.strip() for l in (a - b).elements()]


def plan(running, host, server, keep=None):
    """-> {"commands", "undo", "gone": addresses it stops sending to}. host: the
    address the app knows the device by; its messages come from it from now on,
    or nobody could tell whose they are. keep: the other server of a pair, which
    may go on getting them."""
    running = running.replace("\r", "")
    iface = _interface(running, host)
    if not iface:
        raise ValidationError(f"no interface of this device has the address {host}")
    now = [l.strip() for l in _SENDS.findall(running)]
    mine = [l for l in now if re.fullmatch(rf"logging (host )?{re.escape(server)}", l)]
    other = [l for l in now if l not in mine and not (keep and sends_to(l) == [keep])]
    one = lambda rx: (re.search(rf"(?m)^{rx}\s*$", running) or [None, None])[1]         # noqa: E731
    src, trap = one(r"logging source-interface (\S+)"), one(r"logging trap (\S+)")
    cmds, undo = [], []
    if re.search(r"(?m)^no logging on\s*$", running):
        cmds.append("logging on")
        undo.append("no logging on")
    if src != iface:
        cmds.append(f"logging source-interface {iface}")
        undo.append(f"logging source-interface {src}" if src else f"no logging source-interface {iface}")
    if re.search(r"(?m)^no logging trap\s*$", running) or trap and trap != "informational":
        cmds.append("logging trap informational")                     # IOS's own default
        undo.append(f"logging trap {trap}" if trap else "no logging trap")
    if not mine:
        cmds.append(f"logging host {server}")
        undo.append(f"no logging host {server}")
    cmds += [f"no {l}" for l in other]
    undo += other
    return {"commands": cmds, "undo": undo, "gone": sends_to("\n".join(other))}


def apply(session, plan, arrived):
    """arrived(): did a message from it get here? Leaving config mode makes every
    IOS send one. If none comes the old settings go back.
    -> {"ok", "error", "undone"}"""
    _, errors = session.apply_config(plan["commands"] or ["logging on"])
    why = "; ".join(f"{e['command']}: {_said(e['output'])}" for e in errors)
    if not why and not arrived():
        why = "none of its messages got here; is UDP port 514 blocked on the way?"
    if not why:
        return {"ok": True, "error": None, "undone": False}
    _, errors = session.apply_config(plan["undo"]) if plan["undo"] else (0, [])
    return {"ok": False, "error": why, "undone": not errors}
