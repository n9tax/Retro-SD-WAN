"""Leaving a router properly: log out instead of dropping the line, and don't
hammer one that isn't answering.

    .venv/bin/python tests/test_hangup.py
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                            # noqa: E402
from router import session as S                           # noqa: E402


class Vty:
    """A router that knows a prompt and `logout`. slow: seconds that
    `show slow` takes; refuse: hang up on everyone."""

    def __init__(self, refuse=False):
        self.log, self.calls, self.refuse = [], 0, refuse
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            c, _ = self.sock.accept()
            self.calls += 1
            if self.refuse:
                c.close()
                continue
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf, mode = b"", ""
        while True:
            data = c.recv(4096)
            if not data:
                self.log.append("DROPPED")
                return
            buf += data
            while b"\r" in buf:
                line, buf = buf.split(b"\r", 1)
                cmd = line.replace(b"\x15", b"").decode()
                if cmd:
                    self.log.append(cmd)
                if cmd == "logout" and not mode:
                    c.close()
                    return
                if cmd == "show slow":
                    time.sleep(2)
                mode = "(config)" if cmd.startswith("conf") else "" if cmd == "end" else mode
                c.sendall(f"{cmd}\r\nR1{mode}#".encode())
                if cmd == "show late":            # a log line after the prompt
                    c.sendall(b"\r\n%SYS-5-NOISE\r\nR1#")

    def conf(self):
        return {"id": "r1", "name": "R1", "role": "router", "transport": "telnet",
                "telnet": {"host": "127.0.0.1", "port": self.port}, "login_password": "x"}


def test_logout():
    v = Vty()
    s = S.RouterSession(v.conf)
    s.run("show clock")
    t = time.time()
    s.disconnect()
    time.sleep(0.1)
    assert v.log[-1] == "logout" and time.time() - t < 1, (v.log, time.time() - t)
    # from config mode, which has no logout of its own
    s.run("configure terminal", verbatim=True)
    s.disconnect()
    time.sleep(0.1)
    assert v.log[-1] == "logout" and "DROPPED" not in v.log, v.log
    print("logout OK")


def test_quick():
    """No waiting before a command, and what came in meanwhile isn't its answer."""
    v = Vty()
    s = S.RouterSession(v.conf)
    s.run("show clock")
    t = time.time()
    for _ in range(10):
        assert s.run("show clock") == ""
    assert time.time() - t < 0.5, time.time() - t
    s.run("show late")
    time.sleep(0.1)
    assert s.run("show clock") == ""
    s.disconnect()
    print("quick OK")


def test_retry():
    v = Vty(refuse=True)
    s = S.RouterSession(v.conf)

    def fails():
        try:
            s.run("show clock")
        except S.RouterError as e:
            return str(e)
        raise SystemExit("it connected")
    fails()
    calls, t = v.calls, time.time()
    assert "next try in" in fails() and v.calls == calls and time.time() - t < 0.5
    s.retry_now()                          # a button was pressed
    fails()
    assert v.calls > calls
    v.refuse, s._retry_at = False, time.time() - 1      # the wait is over
    assert s.run("show clock") == "" and s.last_error is None
    s.disconnect()

    # no answer at all: wait longer each time, start over once it answers
    def silent(*_):
        raise OSError("timed out")
    real, S.TelnetTransport = S.TelnetTransport, silent
    waits = []
    for _ in range(7):
        s.retry_now()
        fails()
        waits.append(round(s._retry_at - time.time()))
    S.TelnetTransport = real
    assert waits == [15, 30, 60, 120, 240, 300, 300], waits
    s.retry_now()
    s.run("show clock")
    assert s._silent == 0
    s.disconnect()
    print("retry OK")


def test_stays_out():
    """A request that got its session before the app began to stop."""
    v = Vty()
    s = S.RouterSession(v.conf)
    s.run("show clock")
    s.closed = True
    s.hang_up()
    try:
        s.run("show clock")
        raise SystemExit("it logged in again")
    except S.RouterError as e:
        assert "shutting down" in str(e), e
    time.sleep(0.1)
    assert v.calls == 1 and v.log[-1] == "logout", (v.calls, v.log)
    print("stays out OK")


def test_stopping_the_app():
    """SIGTERM, as systemd sends it, while a command is still running."""
    v, port = Vty(), socket.create_server(("127.0.0.1", 0))
    web = port.getsockname()[1]
    port.close()
    sandbox.config({"devices": [v.conf()], "listen": {"host": "127.0.0.1", "port": web},
                    "backups": {"enabled": False}, "monitoring": {"background": False}})
    app = subprocess.Popen([sys.executable, os.path.join(sandbox.HERE, "..", "app.py")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def ask():
        req = urllib.request.Request(f"http://127.0.0.1:{web}/api/command", json.dumps(
            {"device": "r1", "command": "show slow"}).encode(), {"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except OSError:
            pass
    try:
        for _ in range(100):
            if v.log:
                break
            time.sleep(0.1)
        threading.Thread(target=ask, daemon=True).start()
        for _ in range(100):
            if "show slow" in v.log:
                break
            time.sleep(0.05)
        app.send_signal(signal.SIGTERM)
        app.wait(12)
        time.sleep(0.2)
        assert v.log[-2:] == ["show slow", "logout"] and "DROPPED" not in v.log, v.log
    finally:
        app.kill()
    print("stopping the app OK")


test_logout()
test_quick()
test_retry()
test_stays_out()
test_stopping_the_app()
print("ALL PASS")
