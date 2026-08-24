"""Byte transports for talking to the router: serial console or telnet vty.

Both transports present the same tiny interface:
    write(data: bytes)
    read_available() -> bytes   # non-blocking-ish, returns b"" when idle
    close()
"""
import socket

import serial as pyserial


class SerialTransport:
    name = "serial"

    def __init__(self, port="/dev/ttyS0", baud=9600):
        self.port = port
        self.ser = pyserial.Serial(port, baud, timeout=0.1)

    def write(self, data: bytes):
        self.ser.write(data)

    def read_available(self) -> bytes:
        return self.ser.read(4096)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def describe(self):
        return f"serial {self.port} @ {self.ser.baudrate}"


# Telnet protocol constants (telnetlib was removed from the stdlib in 3.13)
IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240


class TelnetTransport:
    """Minimal telnet client: refuses every option the server proposes,
    which leaves us with a plain 8-bit-ish NVT stream. Plenty for a Cisco vty.
    """

    name = "telnet"

    def __init__(self, host, port=23, connect_timeout=8):
        self.host = host
        self.port = port
        self.sock = socket.create_connection((host, port), timeout=connect_timeout)
        self.sock.settimeout(0.1)
        self._iac_state = 0  # 0=data, 1=saw IAC, 2=saw IAC+cmd (awaiting option)
        self._iac_cmd = 0
        self._in_subneg = False

    def write(self, data: bytes):
        # Escape any literal 0xFF bytes per the telnet spec.
        self.sock.sendall(data.replace(bytes([IAC]), bytes([IAC, IAC])))

    def read_available(self) -> bytes:
        try:
            raw = self.sock.recv(4096)
        except socket.timeout:
            return b""
        except OSError:
            return b""
        if raw == b"":
            raise ConnectionError("telnet connection closed by router")
        return self._filter(raw)

    def _filter(self, raw: bytes) -> bytes:
        """Strip/answer IAC negotiation, return the payload bytes."""
        out = bytearray()
        replies = bytearray()
        for b in raw:
            if self._iac_state == 0:
                if b == IAC:
                    self._iac_state = 1
                elif self._in_subneg:
                    pass  # discard subnegotiation payload
                else:
                    out.append(b)
            elif self._iac_state == 1:
                if b == IAC:  # escaped 0xFF data byte
                    out.append(IAC)
                    self._iac_state = 0
                elif b in (DO, DONT, WILL, WONT):
                    self._iac_cmd = b
                    self._iac_state = 2
                elif b == SB:
                    self._in_subneg = True
                    self._iac_state = 0
                elif b == SE:
                    self._in_subneg = False
                    self._iac_state = 0
                else:
                    self._iac_state = 0  # NOP/GA/etc.
            else:  # state 2: option byte for DO/DONT/WILL/WONT
                if self._iac_cmd == DO:
                    replies += bytes([IAC, WONT, b])
                elif self._iac_cmd == WILL:
                    replies += bytes([IAC, DONT, b])
                self._iac_state = 0
        if replies:
            try:
                self.sock.sendall(bytes(replies))
            except OSError:
                pass
        return bytes(out)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass

    def describe(self):
        return f"telnet {self.host}:{self.port}"

    def local_ip(self):
        return self.sock.getsockname()[0]


class SSHTransport:
    """SSH session to a Cisco device via the system OpenSSH client in a pty.

    Old IOS (12.4-era) only offers SHA1-based key exchange and ssh-rsa host
    keys, which modern paramiko refuses; OpenSSH still supports them behind
    opt-in flags. The password prompt arrives through the pty and is answered
    by RouterSession's normal prompt handling.
    """

    name = "ssh"

    def __init__(self, host, port=22, username="", password="",
                 connect_timeout=10):
        import os
        import stat
        import subprocess
        import tempfile
        self.host = host
        self.port = port
        self._os = os

        # Password via SSH_ASKPASS (no tty games — thread-safe): a tiny
        # helper that prints $CNM_SSH_PW; ssh runs it because
        # SSH_ASKPASS_REQUIRE=force.
        fd, self._askpass = tempfile.mkstemp(prefix="cnm-askpass-")
        os.write(fd, b'#!/bin/sh\nprintf "%s" "$CNM_SSH_PW"\n')
        os.close(fd)
        os.chmod(self._askpass, stat.S_IRWXU)
        env = dict(os.environ,
                   SSH_ASKPASS=self._askpass,
                   SSH_ASKPASS_REQUIRE="force",
                   DISPLAY=os.environ.get("DISPLAY", ":0"),
                   CNM_SSH_PW=password or "")

        legacy = [
            "-oKexAlgorithms=+diffie-hellman-group1-sha1,diffie-hellman-group14-sha1",
            "-oHostKeyAlgorithms=+ssh-rsa",
            "-oPubkeyAcceptedAlgorithms=+ssh-rsa",
            # OpenSSH 10 dropped CBC ciphers from its defaults; IOS 15.0
            # offers nothing else (aes*-cbc/3des-cbc).
            "-oCiphers=+aes128-cbc,aes192-cbc,aes256-cbc,3des-cbc",
        ]
        # Run ssh on a real (non-controlling) pty sized WIDE, so the remote
        # device's terminal is wide too — otherwise IOS's line editor wraps
        # and mangles commands longer than the terminal width. The password
        # still arrives via SSH_ASKPASS, so no controlling-tty tricks needed.
        import fcntl
        import pty as _pty
        import struct
        import termios
        master, slave = _pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 100, 500, 0, 0))
        self.master = master
        self.proc = subprocess.Popen(
            ["ssh", "-tt", "-p", str(port),
             "-oStrictHostKeyChecking=no", "-oUserKnownHostsFile=/dev/null",
             "-oLogLevel=ERROR", "-oNumberOfPasswordPrompts=1",
             f"-oConnectTimeout={connect_timeout}",
             "-oPreferredAuthentications=password,keyboard-interactive",
             "-oPubkeyAuthentication=no",
             *legacy,
             f"{username or 'admin'}@{host}"],
            stdin=slave, stdout=slave, stderr=slave,
            env=env, close_fds=True, start_new_session=True)
        os.close(slave)
        os.set_blocking(master, False)

    def write(self, data: bytes):
        self._os.write(self.master, data)

    def read_available(self) -> bytes:
        try:
            data = self._os.read(self.master, 4096)
            if data == b"":
                raise ConnectionError("ssh session closed")
            return data
        except BlockingIOError:
            if self.proc.poll() is not None:
                raise ConnectionError(
                    f"ssh exited with code {self.proc.returncode}")
            return b""
        except OSError:
            if self.proc.poll() is not None:
                raise ConnectionError(
                    f"ssh exited with code {self.proc.returncode}")
            return b""

    def close(self):
        try:
            self.proc.terminate()
        except Exception:
            pass
        try:
            self._os.close(self.master)
        except Exception:
            pass
        try:
            self._os.unlink(self._askpass)
        except Exception:
            pass

    def describe(self):
        return f"ssh {self.host}:{self.port}"

    def local_ip(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((self.host, self.port))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except OSError:
            return None
