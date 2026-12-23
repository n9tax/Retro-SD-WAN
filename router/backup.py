"""Config backups: each device's running-config kept as versions on disk
(data/backups/<device id>/<YYYYmmdd-HHMMSS>.cfg), with a diff against the
previous version.

A new version is written only when the config really changed. Lines that
differ on every read (timestamps, "Current configuration : N bytes", ntp
clock-period drift) are ignored for that comparison and in diffs, so a
nightly backup of an untouched router doesn't pile up identical copies.
"""
import difflib
import io
import json
import os
import re
import threading
import time
import zipfile

VOLATILE = re.compile(
    r"^(! Last configuration change at|! NVRAM config last updated at"
    r"|! No configuration change since last restart|Building configuration"
    r"|Current configuration\s*:|ntp clock-period )")
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def normalize(text):
    """The lines that matter for "did it change?" and for diffs."""
    lines = [l.rstrip() for l in text.replace("\r", "").split("\n")]
    lines = [l for l in lines if not VOLATILE.match(l)]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def looks_complete(text):
    """A running-config transfer that got cut off must not be stored (it
    would look like half the config was deleted)."""
    return bool(re.search(r"^end\s*$", text.replace("\r", ""), re.M))


class BackupStore:
    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)
        try:
            os.chmod(root, 0o700)            # configs hold password hashes
        except OSError:
            pass
        self._lock = threading.Lock()
        self._state_path = os.path.join(root, "state.json")

    # ----- per-device status (last attempt / success / change / error) -----
    def state(self):
        try:
            with open(self._state_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def record(self, dev, **fields):
        with self._lock:
            st = self.state()
            st.setdefault(dev, {}).update(fields)
            tmp = self._state_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, self._state_path)

    # ----- versions -----
    def _dir(self, dev):
        return os.path.join(self.root, _SAFE.sub("_", dev))

    def versions(self, dev):
        """[{id, t, size}] oldest first."""
        d = self._dir(dev)
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".cfg"))
        except OSError:
            return []
        out = []
        for n in names:
            vid = n[:-4]
            try:
                t = time.mktime(time.strptime(vid, "%Y%m%d-%H%M%S"))
            except ValueError:
                continue
            out.append({"id": vid, "t": t, "size": os.path.getsize(os.path.join(d, n))})
        return out

    def read(self, dev, vid):
        if not re.fullmatch(r"\d{8}-\d{6}", vid or ""):
            raise ValueError("bad version id")
        with open(os.path.join(self._dir(dev), vid + ".cfg"), encoding="utf-8",
                  errors="replace") as f:
            return f.read()

    def save(self, dev, text, now=None, keep=100):
        """Store `text` as a new version if it differs from the latest.
        -> {changed, version, previous, added, removed}."""
        now = now or time.time()
        with self._lock:
            vers = self.versions(dev)
            prev = vers[-1]["id"] if vers else None
            if prev:
                old = normalize(self.read(dev, prev))
                new = normalize(text)
                if old == new:
                    return {"changed": False, "version": prev, "previous": prev,
                            "added": 0, "removed": 0}
                added, removed = _counts(old, new)
            else:
                added, removed = len(normalize(text)), 0
            vid = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
            if prev and vid <= prev:                  # two saves in one second
                vid = time.strftime("%Y%m%d-%H%M%S", time.localtime(
                    time.mktime(time.strptime(prev, "%Y%m%d-%H%M%S")) + 1))
            d = self._dir(dev)
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, vid + ".cfg")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text.replace("\r", ""))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            for v in self.versions(dev)[:-keep] if keep else []:
                os.remove(os.path.join(d, v["id"] + ".cfg"))
            return {"changed": True, "version": vid, "previous": prev,
                    "added": added, "removed": removed}

    def diff(self, dev, a, b):
        """Unified diff from version a to b (volatile lines left out)."""
        old, new = normalize(self.read(dev, a)), normalize(self.read(dev, b))
        added, removed = _counts(old, new)
        text = "\n".join(difflib.unified_diff(old, new, a, b, lineterm="", n=3))
        return {"from": a, "to": b, "diff": text, "added": added, "removed": removed}

    def zip(self, names, all_versions=False):
        """names: {device id: folder/file name}. Latest config per device, or
        every version in a folder per device."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for dev, name in names.items():
                vers = self.versions(dev)
                if not vers:
                    continue
                safe = _SAFE.sub("_", name) or _SAFE.sub("_", dev)
                picks = vers if all_versions else vers[-1:]
                for v in picks:
                    arc = f"{safe}/{v['id']}.cfg" if all_versions else f"{safe}_{v['id']}.cfg"
                    z.writestr(arc, self.read(dev, v["id"]))
        return buf.getvalue()


def _counts(old, new):
    """(lines added, lines removed), line-level only (fast on big configs)."""
    added = removed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, old, new, autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed
