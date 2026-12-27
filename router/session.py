"""RouterSession: a thread-safe IOS exec session over a serial or telnet transport.

Handles login, enable mode, prompt synchronisation, paging, and running
exec/config commands. All access is serialised through a lock so Flask's
threaded request handlers can't interleave bytes on the wire.
"""
import re
import threading
import time

from . import hide
from .transport import SerialTransport, TelnetTransport, SSHTransport

# Matches the tail of the buffer when the router is sitting at a prompt.
PROMPT_RE = re.compile(r"([\w.\-]+)(\((?:config[^)]*|[\w-]+)\))?([#>])\s*$")
SSH_FIRST_PROMPT = 30   # s — key exchange on an old switch + a slow TACACS add up


def ssh_silence(transport):
    """Why an ssh session produced nothing at all. ssh's own debug log says
    how far it got: a path-MTU black hole stalls the key exchange, a slow
    AAA server the password check, a banner/menu the prompt (these all
    looked the same — "nothing came back" — before, and the MTU guess was
    wrong for two devices that PuTTY reached fine)."""
    why = getattr(transport, "stall_reason", None)
    return "no answer over ssh: " + (why() if why else "nothing came back")

MORE_RE = re.compile(r"--\s?[Mm]ore\s?--\s*$")
# [confirm], [yes/no]:, default-answer prompts like "delete all entries? [no]:",
# and filename prompts like "Create directory filename [media]?"
CONFIRM_RE = re.compile(
    r"\[confirm\]\s*$|\[yes/no\]:\s*$|\[(?:yes|no)\]:\s*$|\]\?\s*$")
# Async console log lines (e.g. "*Aug 22 17:41:38.959: %LINEPROTO-5-UPDOWN: ...")
# can land AFTER the prompt; ignore them when deciding whether we're at one.
LOG_LINE_RE = re.compile(r"^\s*(\*|\.|%[A-Z0-9_]+-\d+-)")
# IOS syslog messages look like %FACILITY-SEV-MNEMONIC: — real CLI errors don't.
SYSLOG_RE = re.compile(r"^%[A-Z0-9_]+-\d+-[A-Z0-9_]+:")
# Informational %-messages that do not indicate a failed command.
BENIGN_RE = re.compile(
    r"^% ?(Not all config may be removed"
    r"|.*[Ii]nterface.* set to default"
    r"|.*will be removed"
    r"|The key modulus size is"
    r"|Generating \d+ bit RSA keys)")


# After a failed connection, how long until a page may cause another attempt.
# An open page asks every few seconds; without this it keeps knocking on a
# router that is trying to recover. Buttons (retry_now) don't wait.
# No answer at all doubles the wait each time, up to five minutes: a firewall
# with intrusion prevention takes steady SSH attempts for a break-in, and every
# new one keeps its block going.
RETRY_AFTER = 15
RETRY_MAX = 300


class RouterError(Exception):
    pass


class RouterSession:
    def __init__(self, settings_getter):
        """settings_getter: callable returning the current settings dict."""
        self._get_settings = settings_getter
        self.lock = threading.RLock()
        self.transport = None
        self.hostname = None
        self.last_error = None
        self._prompt_re = None  # hostname-anchored prompt, set after sync
        # "" in exec, "(config)" / "(config-if)" ... otherwise — read off every
        # prompt. The Console tab can leave the shared session in config mode
        # ("conf t"), and the app's own show commands must still work there.
        self.mode = ""
        self._synced = False        # got to a prompt on this transport
        self._retry_at = 0
        self._silent = 0            # connections in a row that got no answer
        self.closed = False         # the app is stopping: stay logged out

    # ---------- connection ----------

    @property
    def connected(self):
        return self.transport is not None

    def describe(self):
        return self.transport.describe() if self.transport else "disconnected"

    def connect(self, kind=None):
        with self.lock:
            if self.closed:
                raise RouterError("the app is shutting down")
            self.disconnect()
            cfg = self._get_settings()
            kind = kind or cfg.get("transport", "serial")
            try:
                if kind == "telnet":
                    t = cfg.get("telnet", {})
                    self.transport = TelnetTransport(
                        t.get("host", "172.24.9.1"), int(t.get("port", 23)))
                elif kind == "ssh":
                    if not cfg.get("login_password"):
                        raise RouterError("ssh needs a login — set the username "
                                          "and login password on the Devices tab")
                    t = cfg.get("ssh") or {}
                    host = t.get("host") or cfg.get("telnet", {}).get(
                        "host", "172.24.9.1")
                    self.transport = SSHTransport(
                        host, int(t.get("port", 22)),
                        username=cfg.get("login_username") or "admin",
                        password=cfg.get("login_password", ""))
                else:
                    s = cfg.get("serial", {})
                    self.transport = SerialTransport(
                        s.get("port", "/dev/ttyS0"), int(s.get("baud", 9600)))
                self._sync()
                self._synced = True
            except Exception as e:
                self.disconnect()
                self.last_error = str(e)
                self._silent = self._silent + 1 if re.search(r"timed out|no answer", str(e)) else 0
                self._retry_at = time.time() + min(RETRY_MAX, RETRY_AFTER * 2 ** max(0, self._silent - 1))
                raise RouterError(f"connect failed: {e}") from e
            self.last_error, self._silent = None, 0
            return self.describe()

    def disconnect(self):
        with self.lock:
            t, synced = self.transport, self._synced
            if t:
                if synced and t.name != "serial":
                    self._log_out()
                self.transport, self._synced = None, False
                t.close()

    def _log_out(self, wait=1.5):
        """Let the router end the session. A connection that is just dropped
        holds its vty until the idle timeout."""
        try:
            if self.mode:
                self._leave_config()
            self._write(b"\x15logout\r")
            end = time.time() + wait
            while time.time() < end:
                self.transport.read_available()       # raises once it hung up
                time.sleep(0.02)
        except (RouterError, ConnectionError, OSError):
            pass

    def hang_up(self, wait=10):
        """disconnect() for when the app is stopping: gives a running command
        `wait` seconds to finish, then drops the line regardless."""
        if self.lock.acquire(timeout=wait):
            try:
                self.disconnect()
            finally:
                self.lock.release()
        elif self.transport:
            self.transport.close()

    def retry_now(self):
        """Someone pressed a button: the next command may connect at once."""
        self._retry_at = 0

    def ensure_connected(self):
        with self.lock:
            if not self.transport:
                left = self._retry_at - time.time()
                if self.last_error and left > 0:
                    raise RouterError(f"connect failed: {self.last_error} "
                                      f"(next try in {left:.0f} s)")
                self.connect()

    # ---------- low level I/O ----------

    def _write(self, data: bytes):
        self.transport.write(data)

    def _read_until(self, done, timeout):
        """Read until done(text) returns truthy or timeout. Handles --More--."""
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = self.transport.read_available()
            if chunk:
                buf += chunk
                tail = buf[-160:].decode("ascii", "replace")
                if MORE_RE.search(tail):
                    self._write(b" ")
                    continue
                if CONFIRM_RE.search(tail):
                    # answer confirmations affirmatively: "yes" for yes/no
                    # style prompts (incl. "...? [no]:"), plain \r for
                    # [confirm] and filename prompts
                    if re.search(r"\[(?:yes/no|yes|no)\]:\s*$", tail):
                        self._write(b"yes\r")
                    else:
                        self._write(b"\r")
                    buf += b" (confirmed) "
                    continue
                text = buf.decode("ascii", "replace")
                if done(text):
                    return text
            else:
                time.sleep(0.03)
        if not bytes(buf).strip() and getattr(self.transport, "name", "") == "ssh":
            raise RouterError(ssh_silence(self.transport))
        raise RouterError(
            "timeout waiting for router prompt; last output:\n"
            + buf[-400:].decode("ascii", "replace"))

    def _find_prompt(self, text, generic=False):
        """Find the prompt at the effective tail of `text`, skipping any
        async syslog lines the console printed after it. Returns
        (text_up_to_prompt, match) or (None, None).

        Once the hostname is known, only hostname-anchored prompts count —
        command output like "R<ip>:<udp>" would otherwise fake a prompt and
        desynchronise the whole exchange."""
        lines = text.split("\n")
        i = len(lines) - 1
        while i >= 0:
            s = lines[i].strip("\r ")
            if s == "" or LOG_LINE_RE.match(s):
                i -= 1
                continue
            break
        if i < 0:
            return None, None
        head = "\n".join(lines[:i + 1])
        pattern = PROMPT_RE if (generic or not self._prompt_re) else self._prompt_re
        m = pattern.search(head, max(0, len(head) - 160))
        if not m:
            return None, None
        return head, m

    def _set_hostname(self, name):
        if name and name != self.hostname or self._prompt_re is None:
            self.hostname = name
            # same group layout as PROMPT_RE: (hostname)(mode)?(symbol)
            self._prompt_re = re.compile(
                "(" + re.escape(name) + r")(\((?:config[^)]*|[\w-]+)\))?([#>])\s*$")

    def _wait_prompt(self, timeout):
        text = self._read_until(lambda t: self._find_prompt(t)[1], timeout)
        head, m = self._find_prompt(text)
        if self._prompt_re is None:
            self._set_hostname(m.group(1))
        self.mode = m.group(2) or ""
        return head, m

    def _leave_config(self):
        if self.mode:
            self._exec_raw("end", timeout=10)

    # ---------- session management ----------

    def _sync(self):
        """Get the far end to a privileged-exec prompt, whatever state it's in."""
        cfg = self._get_settings()
        enable_pw = cfg.get("enable_password", "")
        login_pw = cfg.get("login_password", enable_pw)

        # The device (and so its hostname/prompt) may have changed.
        self._prompt_re = None

        asks = lambda t: (self._find_prompt(t)[1]                       # noqa: E731
                          or re.search(r"[UuPp](sername|assword):\s*$", t[-80:]))
        name, greeting = getattr(self.transport, "name", ""), ""
        if name == "telnet":
            # It speaks first. An early Enter would be an empty password to
            # a router with AAA, and ours would then go out twice.
            try:
                greeting = self._read_until(asks, 3)
            except RouterError:
                pass
        if not greeting:
            # Drain anything stale, then poke the line.
            for _ in range(20):
                if not self.transport.read_available():
                    break
            self._write(b"\r")

        sent_enable = False
        first = name == "ssh"
        for _attempt in range(8):
            # over ssh the first answer only comes after key exchange + login
            text = greeting or self._read_until(asks, timeout=SSH_FIRST_PROMPT if first else 10)
            first, greeting = False, ""
            tail = text[-160:]
            if re.search(r"[Uu]sername:\s*$", tail):
                if not cfg.get("login_username"):
                    raise RouterError("the device asks for a username — set one "
                                      "on the Devices tab")
                self._write(cfg.get("login_username", "").encode() + b"\r")
                continue
            if re.search(r"[Pp]assword:\s*$", tail):
                pw = enable_pw if sent_enable else login_pw
                self._write(pw.encode() + b"\r")
                continue
            _head, m = self._find_prompt(text)
            if m:
                mode, sym = m.group(2), m.group(3)
                if mode:  # stuck in config mode from a previous session
                    self._write(b"end\r")
                    continue
                if sym == ">":
                    sent_enable = True
                    self._write(b"enable\r")
                    continue
                # privileged exec — disable paging and we're done
                self._exec_raw("terminal length 0", timeout=10)
                return
        raise RouterError("could not reach privileged exec mode")

    def _exec_raw(self, command, timeout=30):
        """Send one exec command, return output with echo+prompt stripped."""
        # Drain any noise (console logging messages etc.) before sending. Telnet
        # would wait 0.1 s for some, and the phone line test counts on speed.
        waiting = getattr(self.transport, "waiting", None)
        if waiting is None or waiting():
            self.transport.read_available()
        # Ctrl-U first: kills any stale partial input left in the line
        # editor by an earlier interrupted write, which would otherwise be
        # prepended to this command and corrupt it.
        self._write(b"\x15" + command.encode() + b"\r")
        text, m = self._wait_prompt(timeout)
        text = text[:m.start()].rstrip()
        # Strip the echoed command (first line).
        lines = text.split("\n")
        if lines and command.strip() in lines[0]:
            lines = lines[1:]
        return "\n".join(lines).strip("\r\n")

    # ---------- public API ----------

    def run(self, command, timeout=30, verbatim=False):
        """Run one exec-mode command with automatic reconnect on failure.
        In config mode it goes out as `do <command>`, so a config session
        someone opened from the Console stays where it is. verbatim: send
        exactly what was typed (the Console itself)."""
        def line():
            if self.mode and not verbatim and not command.startswith("do "):
                return "do " + command
            return command
        with self.lock:
            self.ensure_connected()
            try:
                return self._exec_raw(line(), timeout)
            except (RouterError, ConnectionError, OSError):
                # One retry after a full resync (line noise, dropped telnet...)
                self.connect()
                return self._exec_raw(line(), timeout)

    def run_many(self, commands, timeout=30):
        with self.lock:
            return {c: self.run(c, timeout) for c in commands}

    def apply_config(self, lines, timeout=20):
        """Enter config mode, apply lines, return per-line output and errors."""
        results, errors = [], []
        with self.lock:
            self.ensure_connected()
            try:
                # never apply into whatever sub-mode the Console left behind
                self._leave_config()
                self._exec_raw("configure terminal", timeout=10)
            except (RouterError, ConnectionError, OSError):
                # dead transport (vty idle timeout, dropped ssh) — resync
                self.connect()
                self._exec_raw("configure terminal", timeout=10)
            try:
                for line in lines:
                    line = line.strip()
                    if not line or line.startswith("!"):
                        continue
                    shown = hide.command(line)
                    try:
                        out = self._exec_raw(line, timeout=timeout)
                    except RouterError as e:
                        if shown == line:
                            raise
                        raise RouterError(f"no answer to '{shown}'") from None      # it quotes the echo
                    except (ConnectionError, OSError) as e:
                        # mid-apply drop: don't blind-retry config lines —
                        # report cleanly so the user re-checks and re-applies
                        raise RouterError(
                            f"connection lost while applying '{shown}' — "
                            f"lines before it are in; verify and re-apply "
                            f"({e})") from e
                    results.append({"command": line, "output": out})
                    if any((l.strip().startswith("%")
                            or re.match(r"(?i)^(failed[:\s]|please configure|"
                                        r"error[:\s]|cannot |unable to )",
                                        l.strip()))
                           and not SYSLOG_RE.match(l.strip())
                           and not BENIGN_RE.match(l.strip())
                           for l in out.splitlines()):
                        errors.append({"command": line, "output": out})
            finally:
                try:
                    self._exec_raw("end", timeout=10)
                except (RouterError, ConnectionError, OSError):
                    pass
        return results, errors

    def save_config(self):
        with self.lock:
            self.ensure_connected()
            self._leave_config()          # write memory is exec-only
            self.transport.read_available()
            self._write(b"write memory\r")
            text = self._read_until(
                lambda t: re.search(r"\[OK\]|\[confirm\]|#\s*$", t[-120:]),
                timeout=60)
            if "[confirm]" in text[-120:]:
                self._write(b"\r")
                text += self._read_until(
                    lambda t: PROMPT_RE.search(t[-120:]), timeout=60)
            # settle back to a clean prompt
            self._write(b"\r")
            self._wait_prompt(15)
            return "[OK]" in text
