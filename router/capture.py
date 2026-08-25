"""Packet capture backend for the SD-WAN box — the local half of
'mirror me this data'.

The UniFi switch mirrors a source port to the port this PC is plugged
into; here we tap the NIC on that port with tcpdump. One capture runs at
a time. Live mode streams tcpdump's own summary lines into a ring buffer
the browser polls; pcap mode writes a bounded .pcap to download into real
Wireshark.

Capture needs CAP_NET_RAW. The app runs unprivileged, so the operator
grants it once to tcpdump:
    sudo setcap cap_net_raw,cap_net_admin+eip $(command -v tcpdump)
status() reports exactly this when it's missing.
"""
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections import deque


IFNAME_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,32}$")
_SKIP_IF = ("lo",)


def list_interfaces():
    """Real NICs from sysfs, with link state; virtual bridges flagged."""
    out = []
    base = "/sys/class/net"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    for n in names:
        if n in _SKIP_IF:
            continue
        try:
            state = open(f"{base}/{n}/operstate").read().strip()
        except OSError:
            state = "unknown"
        virtual = os.path.exists(f"{base}/{n}/bridge") or \
            n.startswith(("virbr", "veth", "docker", "br-", "tap"))
        out.append({"name": n, "state": state, "virtual": virtual})
    return out


def _tcpdump():
    return shutil.which("tcpdump")


def status():
    """What the capture engine can and can't do right now."""
    td = _tcpdump()
    if not td:
        return {"ok": False, "tool": None,
                "reason": "tcpdump is not installed"}
    # `-L` opens the device to list its link-layer types, so it surfaces a
    # permission problem without waiting for a packet. Success prints the
    # DLT list; failure prints the CAP_NET_RAW error.
    try:
        r = subprocess.run([td, "-i", "lo", "-L"],
                           capture_output=True, text=True, timeout=5)
        out = (r.stdout or "") + (r.stderr or "")
        denied = re.search(r"permission|CAP_NET_RAW", out, re.I)
        ok = not denied
        reason = "" if ok else _perm_hint(td, out)
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, reason = False, str(e)
    return {"ok": ok, "tool": td, "reason": reason}


def _perm_hint(td, stderr):
    if re.search(r"permission|CAP_NET_RAW", stderr or "", re.I):
        return ("no capture privilege — grant it once with:  "
                f"sudo setcap cap_net_raw,cap_net_admin+eip {td}")
    return (stderr or "capture failed").strip().splitlines()[-1][:200]


def _bpf_args(flt):
    """A BPF filter is passed as separate argv tokens (never a shell), so
    injection isn't possible; we still reject tokens that look like tcpdump
    options so a filter can't smuggle flags."""
    flt = (flt or "").strip()
    if not flt:
        return []
    try:
        toks = shlex.split(flt)
    except ValueError:
        raise ValueError("unbalanced quotes in filter")
    for t in toks:
        if t.startswith("-"):
            raise ValueError(f"filter token {t!r} looks like an option")
    return toks


class Capture:
    """One capture at a time, guarded by a lock."""

    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.lock = threading.Lock()
        self.proc = None
        self.reader = None
        self.lines = deque(maxlen=4000)
        self.seq = 0
        self.meta = {}          # iface, filter, mode, started, pcap

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def _valid_iface(self, iface):
        if not IFNAME_RE.match(iface or ""):
            raise ValueError(f"bad interface name {iface!r}")
        if iface not in {i["name"] for i in list_interfaces()}:
            raise ValueError(f"no such interface {iface!r}")

    def start(self, iface, flt="", mode="live", seconds=0, count=0):
        with self.lock:
            if self.running():
                raise RuntimeError("a capture is already running — stop it first")
            self._valid_iface(iface)
            td = _tcpdump()
            if not td:
                raise RuntimeError("tcpdump is not installed")
            bpf = _bpf_args(flt)
            self.lines.clear()
            self.seq = 0
            pcap = None
            if mode == "pcap":
                pcap = os.path.join(self.out_dir, "capture.pcap")
                # -w file, packet-buffered; bound by count or a watchdog timer
                args = [td, "-i", iface, "-n", "-U", "-w", pcap]
                if count:
                    args += ["-c", str(int(count))]
                args += bpf
            else:
                # live text: timestamped, line-buffered, one packet per line
                args = [td, "-i", iface, "-n", "-tttt", "-l", "-q"]
                if count:
                    args += ["-c", str(int(count))]
                args += bpf
            self.proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1)
            self.meta = {"iface": iface, "filter": flt, "mode": mode,
                         "started": time.time(), "pcap": pcap,
                         "args": " ".join(shlex.quote(a) for a in args)}
            self.reader = threading.Thread(target=self._pump, daemon=True)
            self.reader.start()
            if seconds:
                threading.Timer(min(int(seconds), 3600), self.stop).start()
        return dict(self.meta)

    def _pump(self):
        proc = self.proc
        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            with self.lock:
                self.seq += 1
                self.lines.append({"n": self.seq, "t": line})

    def stop(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            done = dict(self.meta)
        return done

    def snapshot(self, cursor=0):
        with self.lock:
            new = [x for x in self.lines if x["n"] > cursor]
            cur = self.seq
            running = self.running()
            meta = dict(self.meta)
        # in pcap mode there are no text lines; report size instead
        pcap_size = None
        if meta.get("pcap") and os.path.exists(meta["pcap"]):
            pcap_size = os.path.getsize(meta["pcap"])
        return {"lines": new, "cursor": cur, "running": running,
                "meta": meta, "pcap_size": pcap_size}
