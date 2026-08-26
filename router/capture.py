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
import pty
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


APP_ERSPAN_SESSION = 66   # the session id the app owns on any switch


def erspan_source_commands(source, direction, dest_ip, origin_ip,
                           erspan_id, sid=APP_ERSPAN_SESSION):
    """IOS-XE ERSPAN source session: mirror `source` (an interface like
    Gi1/0/12, or 'vlan 20') and GRE-encapsulate it to dest_ip. `no
    shutdown` lives at session level, not under destination (learned the
    hard way). Rebuilt from scratch each time so the source can change."""
    d = {"rx": "rx", "tx": "tx", "both": "both"}.get(direction, "both")
    src = source.strip()
    src_line = (f" source vlan {src.split()[-1]}"
                if src.lower().startswith("vlan")
                else f" source interface {src} {d}")
    if not src.lower().startswith("vlan"):
        src_line = f" source interface {src} {d}"
    # ORDER IS LOAD-BEARING. `no shutdown` must come AFTER the destination
    # block is complete: issued before it, IOS-XE accepts every line
    # without error, reports "Admin Enabled" — and then silently discards
    # the whole session moments later, mirroring nothing. Cost an evening.
    return [
        f"no monitor session {sid}",
        f"monitor session {sid} type erspan-source",
        src_line,
        " destination",
        f"  erspan-id {int(erspan_id)}",
        f"  ip address {dest_ip}",
        f"  origin ip address {origin_ip}",
        "  exit",
        " no shutdown",
        " exit",
    ]


def erspan_teardown_commands(sid=APP_ERSPAN_SESSION):
    return [f"no monitor session {sid}"]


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
        self._chain = []
        self.on_stop = None
        # Bumped on every start. A timeout timer captures the generation it
        # was created for and does nothing if a newer capture has begun —
        # otherwise a late timer from a previous run tears down the mirror
        # session of the capture you just started.
        self.gen = 0
        self._timer = None

    def running(self):
        """The capture is only alive if EVERY stage is. In ERSPAN mode the
        head (tcpdump) can die while tshark sits waiting on a pipe that
        will never close — which used to look like a running capture that
        never produced another packet."""
        if self.proc is None or self.proc.poll() is not None:
            return False
        return all(p.poll() is None for p in getattr(self, "_chain", []) if p)

    def _valid_iface(self, iface):
        if not IFNAME_RE.match(iface or ""):
            raise ValueError(f"bad interface name {iface!r}")
        if iface not in {i["name"] for i in list_interfaces()}:
            raise ValueError(f"no such interface {iface!r}")

    def start(self, iface, flt="", mode="live", seconds=0, count=0,
              decode=False, on_stop=None):
        if not self.running() and (self.proc or getattr(self, "_chain", [])):
            self.stop()      # reap a half-dead pipeline instead of wedging
        self.gen += 1
        gen = self.gen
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
            self.on_stop = on_stop      # called once when capture ends
            pcap = None
            if decode:
                return self._start_decoded(td, iface, flt, bpf, seconds, gen)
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
                self._timer = threading.Timer(
                    min(int(seconds), 3600), self._expire, args=(gen,))
                self._timer.daemon = True
                self._timer.start()
        return dict(self.meta)

    def _start_decoded(self, td, iface, flt, bpf, seconds, gen=None):
        """ERSPAN mode: tcpdump writes the GRE-wrapped stream to a pcap AND
        pipes it to tshark, which peels off the ERSPAN/GRE headers and
        prints the INNER packets. Wireshark opens the same pcap and does
        the same decode, so the download stays useful."""
        ts = shutil.which("tshark")
        if not ts:
            raise RuntimeError("tshark (wireshark-cli) is needed to decode ERSPAN")
        pcap = os.path.join(self.out_dir, "capture.pcap")
        # Two independent readers of the same NIC rather than a pipeline:
        #   tcpdump  -> the .pcap file (for Wireshark)
        #   tshark   -> live decoded lines
        # Piping tcpdump into tshark looks tidier but tshark block-buffers
        # a pipe (~4KB) no matter what stdbuf says, so the live view froze
        # while the file kept growing. Reading the wire twice costs a
        # little CPU and keeps both outputs immediate.
        # tcpdump owns the wire (it has CAP_NET_RAW; tshark's dumpcap
        # usually doesn't), writes the pcap, and pipes the same stream to
        # tshark for decoding. tshark's stdout is a PTY, not a pipe:
        # given a pipe it block-buffers ~4KB regardless of -l or stdbuf,
        # which froze the live view while the file kept growing.
        dump = subprocess.Popen(
            [td, "-i", iface, "-n", "-U", "-w", pcap] + bpf,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # tshark decodes the ERSPAN payload (tcpdump only sees the GRE
        # wrapper), but it block-buffers a pipe no matter what — -l, stdbuf
        # and even a pty all failed to make it stream. So don't stream it:
        # re-read the growing pcap in short passes and emit only packets we
        # haven't shown yet. Decode lag is one pass, not one 4KB block.
        script = (
            f'n=0; while :; do '
            f'  m=$("{ts}" -r "{pcap}" -n -Y "erspan or gre" 2>/dev/null '
            f'      | tail -n +$((n+1))); '
            f'  if [ -n "$m" ]; then printf "%s\\n" "$m"; '
            f'     n=$((n + $(printf "%s\\n" "$m" | wc -l))); fi; '
            f'  sleep 1; done')
        shark = subprocess.Popen(["sh", "-c", script],
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL,
                                 text=True, bufsize=1)
        self.proc = shark
        self._chain = [dump]
        self.meta = {"iface": iface, "filter": flt, "mode": "erspan",
                     "started": time.time(), "pcap": pcap,
                     "args": f"{td} -i {iface} … | tshark (ERSPAN decode)"}
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()
        if seconds:
            self._timer = threading.Timer(
                min(int(seconds), 3600), self._expire,
                args=(gen if gen is not None else self.gen,))
            self._timer.daemon = True
            self._timer.start()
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

    def _expire(self, gen):
        """Timeout handler: only stops the capture it was created for."""
        if gen == self.gen:
            self.stop()

    def stop(self, gen=None):
        """Kill the pipeline. Deliberately does NOT hold self.lock while
        waiting on processes: _pump holds that lock for every line it
        appends, so waiting under it deadlocks a busy capture — which is
        exactly what a timeout fires into. Only the small bookkeeping at
        the end is locked."""
        if gen is not None and gen != self.gen:
            return dict(self.meta)     # stale caller, not our capture
        if self._timer:
            self._timer.cancel()
            self._timer = None
        procs = [self.proc] + list(getattr(self, "_chain", []))
        # head of the pipeline first, so the rest see EOF and drain
        for p in reversed([p for p in procs if p]):
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        for p in procs:
            if not p:
                continue
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                    p.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        with self.lock:
            self._chain = []
            done = dict(self.meta)
            cb = getattr(self, "on_stop", None)
            self.on_stop = None
        if cb:
            try:
                cb()          # tear the switch's mirror down with us
            except Exception:
                pass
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
