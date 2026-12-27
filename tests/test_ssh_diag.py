"""What the app says when ssh goes wrong, with the real OpenSSH client
against tiny local fake servers:

    .venv/bin/python tests/test_ssh_diag.py

- a closed port: ssh quits, and its own reason ("Connection refused")
  reaches the error;
- a server that accepts but never greets: "never sent its SSH greeting";
- a server that greets, then says nothing (the path-MTU / slow-device
  case): "stalled in the key exchange".
"""
import os
import shutil
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from router.session import ssh_silence          # noqa: E402
from router.transport import SSHTransport, explain_ssh_error   # noqa: E402

# the messages no ssh option can get round get explained in plain words
assert "shorter than 1024 bits" in explain_ssh_error(
    "ssh_dispatch_run_fatal: Connection to 192.0.2.5 port 22: Invalid key length")
assert "modulus 2048" in explain_ssh_error(
    "Unable to negotiate with 10.1.1.1 port 22: no matching host key type found. Their offer: ssh-dss")
assert "rejected" in explain_ssh_error("user@10.1.1.1: Permission denied (password).")
assert explain_ssh_error("ssh: connect to host 10.1.1.1 port 22: Connection refused") == ""
assert "firewall" in explain_ssh_error("ssh: connect to host 10.1.1.1 port 22: Connection timed out")
print("explanations OK")


def fake_server(greeting):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    held = []

    def run():
        while True:
            c, _ = srv.accept()
            held.append(c)                       # keep it open, say nothing more
            if greeting:
                c.sendall(greeting)
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def drive(port, secs):
    """Read for a while like the session does -> (output, error or None, transport)."""
    t = SSHTransport("127.0.0.1", port, username="probe", password="x", connect_timeout=5)
    out, err, end = b"", None, time.time() + secs
    while time.time() < end:
        try:
            out += t.read_available()
        except ConnectionError as e:
            err = str(e)
            break
        time.sleep(0.05)
    return out, err, t


def main():
    if not shutil.which("ssh"):
        print("SKIP: no ssh client")
        return
    # closed port: ssh gives up at once, and says why
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = s.getsockname()[1]
    s.close()
    out, err, t = drive(closed, 8)
    t.close()
    assert err and "refused" in err.lower(), err
    assert not os.path.exists(t._log) and not os.path.exists(t._askpass)   # cleaned up
    print("closed port OK:", err)

    # accepts, never greets
    out, err, t = drive(fake_server(None), 3)
    msg = ssh_silence(t)
    t.close()
    assert err is None and not out.strip(), (err, out)
    assert "never sent its SSH greeting" in msg, msg
    print("silent server OK:", msg[:90], "…")

    # greets, then silence in the key exchange
    out, err, t = drive(fake_server(b"SSH-2.0-Cisco-1.25\r\n"), 3)
    msg = ssh_silence(t)
    t.close()
    assert err is None, err
    assert "key exchange" in msg and "last step" in msg, msg
    print("stalled key exchange OK:", msg[:90], "…")
    print("ALL PASS")


main()
