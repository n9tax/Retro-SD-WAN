"""Two copies of this app: one at home, one that travels with the show.

The show server asks the home server every few seconds. While home answers it is
on standby: it takes over home's settings, maps, directories and accounts, and
leaves the gear alone (no polling, no backups). Without an answer for AWAY seconds
it takes charge. When it is back, whatever was changed on it meanwhile is offered
on the home server, one record at a time; the home server's owner takes it or
leaves it, and either way both are the same again.

How: the show server remembers what it last got from home (the base). Its own
changes are the difference between that and what it has now. They are put on top
of whatever home has by then, so edits on both sides don't overwrite each other.
"""
import base64
import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.request
import zlib

from .generate import ValidationError

EVERY, AWAY, TIMEOUT = 20, 120, 8
PATH = "/api/twin/sync"
IDS = ("id", "num", "number")                    # what tells the records of a list apart
IGNORE = {"rev", "saved", "last_login"}          # bookkeeping, not a change
SECRET = ("password", "hash", "secret", "community", "key", "pin")
DOTS = "•" * 8


# ---------- between the two: sealed with a key both have ----------

def new_key():
    return secrets.token_hex(24)


def _seal(key, obj, side):
    """bytes nobody without the key can read or change. side: who is talking."""
    k = hashlib.sha256(f"{side}:{key}".encode()).digest()
    data, nonce = zlib.compress(json.dumps(obj).encode(), 1), secrets.token_bytes(16)
    pad = hashlib.shake_256(k + b"pad" + nonce).digest(len(data))
    box = nonce + (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(data), "big")
    return hmac.new(k, b"mac" + box, hashlib.sha256).digest() + box


def _open(key, raw, side):
    k = hashlib.sha256(f"{side}:{key}".encode()).digest()
    if len(raw) < 49 or not hmac.compare_digest(raw[:32], hmac.new(k, b"mac" + raw[32:], hashlib.sha256).digest()):
        raise PermissionError("the two servers don't have the same key")
    nonce, data = raw[32:48], raw[48:]
    pad = hashlib.shake_256(k + b"pad" + nonce).digest(len(data))
    return json.loads(zlib.decompress((int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(data), "big")))


# ---------- differences ----------

def _key_of(*lists):
    """The field that tells the records of these lists apart, or None"""
    if not all(isinstance(l, list) for l in lists) or not any(lists):
        return None
    for k in IDS:
        if all(isinstance(r, dict) and isinstance(r.get(k), (str, int)) for l in lists for r in l) and \
                all(len({r[k] for r in l}) == len(l) for l in lists):
            return k
    return None


def diff(a, b, at=()):
    """What makes b out of a: [["set", path, value] | ["del", path]]. A step in a
    path is a dict's key, or [field, value] for the record of a list."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in [*a, *(k for k in b if k not in a)]:
            if k in IGNORE:
                continue
            if k not in b:
                out.append(["del", [*at, k]])
            elif k not in a:
                out.append(["set", [*at, k], b[k]])
            else:
                out += diff(a[k], b[k], (*at, k))
        return out
    k = _key_of(a, b)
    if k:
        was, now, out = {r[k]: r for r in a}, {r[k]: r for r in b}, []
        for i in [*was, *(i for i in now if i not in was)]:
            if i not in now:
                out.append(["del", [*at, [k, i]]])
            elif i not in was:
                out.append(["set", [*at, [k, i]], now[i]])
            else:
                out += diff(was[i], now[i], (*at, [k, i]))
        return out
    return [] if a == b else [["set", list(at), b]]


def _step(o, s):
    if isinstance(s, list):
        return next((r for r in o if isinstance(r, dict) and r.get(s[0]) == s[1]), None) if isinstance(o, list) else None
    return o.get(s) if isinstance(o, dict) else None


def look(doc, path):
    for s in path:
        doc = _step(doc, s)
        if doc is None:
            return None
    return doc


def patch(doc, ops):
    """-> (the document with the changes made, the ones whose place is gone)"""
    doc, lost = copy.deepcopy(doc), []
    for op in ops:
        kind, path = op[0], op[1]
        box = look(doc, path[:-1])
        s = path[-1] if path else None
        if s is None:
            doc = copy.deepcopy(op[2])
        elif isinstance(s, list) and isinstance(box, list):
            i = next((i for i, r in enumerate(box) if isinstance(r, dict) and r.get(s[0]) == s[1]), None)
            if kind == "del":
                if i is not None:
                    del box[i]
            elif i is None:
                box.append(copy.deepcopy(op[2]))
            else:
                box[i] = copy.deepcopy(op[2])
        elif isinstance(s, str) and isinstance(box, dict):
            if kind == "del":
                box.pop(s, None)
            else:
                box[s] = copy.deepcopy(op[2])
        elif kind != "del":
            lost.append(op)
    return doc, lost


def _record(path):
    """The part of a path that names one record: what is taken or left as a whole."""
    for i, s in enumerate(path):
        if isinstance(s, list):
            return path[:i + 1]
    return path[:2]


def items(name, base, mine):
    """The changes in one document, a record at a time: [{id, doc, at, ops}]"""
    out = {}
    for op in diff(base, mine):
        at = _record(op[1])
        out.setdefault(json.dumps(at), {"doc": name, "at": at, "ops": []})["ops"].append(op)
    for it in out.values():
        it["id"] = hashlib.sha256(json.dumps([name, it["ops"]], sort_keys=True).encode()).hexdigest()[:16]
    return list(out.values())


# ---------- in words ----------

_WHAT = {"media": "Audio or picture", "directory": "Phone list", "showmap": "Show map", "phonebook": "Directory page",
         "users": "Account", "devices": "Device", "systems": "Phone system", "codes": "Place code",
         "radius/users": "RADIUS user", "radius/clients": "RADIUS client",
         "radius/enabled": "RADIUS server"}


def _say(k, v):
    if any(s in str(k).lower() for s in SECRET):
        return DOTS if v else "none"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if v is None or v == "":
        return "nothing"
    if isinstance(v, (dict, list)):
        return f"{len(v)} entries" if v else "nothing"
    return str(v)[:80]


def words(it, home, names):
    """{title, kind, lines} for a change, against what the home server has now.
    names: device id -> name"""
    at, doc = it["at"], it["doc"]
    old, new = look(home, at), look(patch(home, it["ops"])[0], at)
    whole = len(it["ops"]) == 1 and it["ops"][0][1] == at
    kind = "removed" if new is None else "new" if old is None else "changed"
    rec = new if isinstance(new, dict) else old if isinstance(old, dict) else {}
    last = at[-1][1] if at and isinstance(at[-1], list) else (at[-1] if at else "")
    part = at[0] if doc == "config" and at else f"{doc}/{at[0]}" if doc == "radius" and at else doc
    if doc == "config" and at[:2] == ["call_audit", "circuits"]:
        def end(e):
            place = str((e or {}).get("place") or "")
            place = names.get(place[4:], place[4:]) if place.startswith("dev:") else place.split(":")[-1]
            return f"{place or 'nowhere'} {(e or {}).get('port') or ''}".strip()
        title = f"{rec.get('type') or 'T1'} circuit {last}: {end(rec.get('a'))} to {end(rec.get('z'))}"
    elif doc == "config" and at[0] == "call_audit":
        title = f"{_WHAT.get(at[1] if len(at) > 1 else '', 'Call audit')}: {rec.get('name') or last}"
    elif doc == "config" and at[0] != "devices":
        title = "Setting: " + " ".join(str(s) for s in at).replace("_", " ")
    elif doc == "directory":
        title = f"Phone list: {last} {rec.get('first') or ''} {rec.get('last') or ''}".rstrip()
    else:
        title = f"{_WHAT.get(part, part)}: {rec.get('name') or last}"
    lines = []
    if whole and isinstance(new, dict) and old is None:
        # what the title already says, and what only the app understands, is left out
        lines = [f"{k}: {_say(k, v)}" for k, v in new.items()
                 if k not in IGNORE and k not in IDS and k not in ("name", "first", "last") and not isinstance(v, (dict, list)) and v not in ("", None)]
    elif doc == "media":
        lines = [] if new is None else [f"{int(str(new).split(':')[1]) // 1024 + 1} KB"]
    elif new is not None:
        for op in it["ops"]:
            way = [str(s[1]) if isinstance(s, list) else s for s in op[1][len(at):]] or [str(last)]
            was, now = look(home, op[1]), op[2] if op[0] == "set" else None
            a, b = _say(way[-1], was), _say(way[-1], now)
            lines.append(f"{' '.join(way)}: " + (f"{a} → {b}" if a != b else "changed"))
    more = len(lines) - 8
    return {"title": title, "kind": kind, "lines": lines[:8] + ([f"and {more} more"] if more > 0 else [])}


# ---------- files ----------

def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _read(path, empty):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return empty


class Doc:
    """One of the app's files, as the two servers compare it."""

    def __init__(self, path, empty, lock=None, load=None, save=None, mode=0o644, oneway=False):
        self.path, self.empty, self.lock, self.mode = path, empty, lock or threading.Lock(), mode
        self._load, self._save = load, save
        self.oneway = oneway                      # home's version always wins, nothing is offered

    def read(self):
        return self._load() if self._load else _read(self.path, copy.deepcopy(self.empty))

    def write(self, d):
        if self._save:
            return self._save(d)
        _write(self.path, d)
        os.chmod(self.path, self.mode)


class Media:
    """The media folder as a document: {file: "sha:size"}"""

    def __init__(self, folder):
        self.folder, self.seen = folder, {}

    def read(self):
        out = {}
        for root, _, files in os.walk(self.folder):
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, self.folder).replace(os.sep, "/")
                if any(p.startswith(".") for p in rel.split("/")):
                    continue
                try:
                    st = os.stat(full)
                    mark = (st.st_mtime_ns, st.st_size)
                    if self.seen.get(rel, (None,))[0] != mark:
                        with open(full, "rb") as h:
                            self.seen[rel] = (mark, hashlib.file_digest(h, "sha256").hexdigest())
                    out[rel] = f"{self.seen[rel][1]}:{st.st_size}"
                except FileNotFoundError:
                    pass                          # deleted while we looked
        return out

    def place(self, rel):
        full = os.path.realpath(os.path.join(self.folder, rel))
        if not full.startswith(os.path.realpath(self.folder) + os.sep) or "/." in "/" + rel:
            raise ValidationError(f"{rel!r} isn't in the media folder")
        return full

    def bytes(self, rel):
        with open(self.place(rel), "rb") as f:
            return f.read()

    def put(self, rel, data, mark):
        if f"{hashlib.sha256(data).hexdigest()}:{len(data)}" != mark:
            raise ValidationError(f"{rel} didn't arrive whole")
        full = self.place(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = os.path.join(os.path.dirname(full), ".twin.tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, full)

    def drop(self, rel):
        try:
            os.remove(self.place(rel))
        except FileNotFoundError:
            pass


# ---------- the pair ----------

class Twin:
    def __init__(self, folder, docs, media, changed=None, names=None, standby=None):
        """docs: {name: Doc}. changed(name, before, after): a document was replaced.
        standby(): this server was in charge and isn't any more."""
        self.standby = standby or (lambda: None)
        self.conf_path = os.path.join(folder, "twin.json")
        self.base_path = os.path.join(folder, "twin-base.json")
        self.wait_path = os.path.join(folder, "twin-waiting.json")
        self.hold = os.path.join(folder, "twin-files")
        self.docs, self.media = docs, media
        self.changed, self.names = changed or (lambda *a: None), names or (lambda: {})
        self.lock = threading.RLock()
        self.error, self.last_ok, self.last_try = None, None, None
        self.since = time.time()
        self.active = bool(_read(self.base_path, {}).get("active"))
        self._kick = threading.Event()
        self._thread = None

    # -- settings --

    def conf(self):
        return {"role": "", "peer": "", "key": "", **_read(self.conf_path, {})}

    def setup(self, role, peer="", key=""):
        old = self.conf()
        if role not in ("", "home", "show"):
            raise ValidationError("this server is either the home or the show server")
        peer, key = str(peer or "").strip().rstrip("/"), str(key or "").strip() or old["key"]
        if role == "show":
            if peer and "://" not in peer:
                peer = "http://" + peer
            if not peer.startswith(("http://", "https://")):
                raise ValidationError("give the home server's address, like 192.0.2.5:8080")
            if len(key) < 32:
                raise ValidationError("paste the key the home server shows")
        elif role == "home" and not key:
            key = new_key()
        with self.lock:
            if role != old["role"] or peer != old["peer"] or key != old["key"]:
                # another partner: what came from the last one says nothing about this one
                for p in (self.base_path, self.wait_path):
                    if os.path.exists(p):
                        os.remove(p)
                self.active, self.last_ok, self.since, self.error = False, None, time.time(), None
            _write(self.conf_path, {"role": role, "peer": peer if role == "show" else "", "key": key})
        self._kick.set()

    def quiet(self):
        """Leave the gear alone? The show server while home is there."""
        return self.conf()["role"] == "show" and not self.active

    # -- the home server's side --

    def _have(self):
        out = {n: d.read() for n, d in self.docs.items()}
        out["media"] = self.media.read()
        return out

    def _waiting(self):
        return {"t": None, "active": False, "items": [], "refused": [], **_read(self.wait_path, {})}

    def partner(self):
        """The other server's IP address, as far as it is known"""
        c = self.conf()
        host = c["peer"].split("://")[-1].split("/")[0].rsplit(":", 1)[0] if c["role"] == "show" else \
            self._waiting().get("from") if c["role"] == "home" else None
        return host if host and re.fullmatch(r"\d+(\.\d+){3}", host) else None

    def answer(self, raw, who=None):
        """What the show server gets for its sealed question."""
        c = self.conf()
        if c["role"] != "home":
            raise PermissionError("this isn't the home server")
        q = _open(c["key"], raw, "show")
        out = {"n": q["n"]}
        if q["do"] == "sync":
            have = self._have()
            tag = hashlib.sha256(json.dumps(have, sort_keys=True).encode()).hexdigest()
            with self.lock:
                w = self._waiting()
                self.last_ok = time.time()
                if w["active"] and not q["active"]:
                    print("[two servers] the show server is back", flush=True)
                out |= {"tag": tag, "refused": w["refused"], "got": sorted(i["id"] for i in w["items"])}
                if w["active"] != q["active"] or not w["t"] or time.time() - w["t"] > 600 or w.get("from") != who:
                    _write(self.wait_path, {**w, "active": q["active"], "t": time.time(), "from": who})
            if q.get("tag") != tag:
                out["docs"] = have
        elif q["do"] == "items":
            with self.lock:
                w = self._waiting()
                ids = {i["id"] for i in q["items"]}
                _write(self.wait_path, {**w, "t": time.time(), "items": q["items"],
                                        "refused": [i for i in w["refused"] if i in ids]})
                self._tidy(q["items"])
        elif q["do"] == "get":
            out["data"] = base64.b64encode(self.media.bytes(q["file"])).decode()
        elif q["do"] == "put":
            data = base64.b64decode(q["data"])
            sha = hashlib.sha256(data).hexdigest()
            os.makedirs(self.hold, exist_ok=True)
            with open(os.path.join(self.hold, sha), "wb") as f:
                f.write(data)
        return _seal(c["key"], out, "home")

    def _tidy(self, its):
        """Files sent along with changes that aren't waiting any more"""
        keep = {op[2].split(":")[0] for i in its if i["doc"] == "media" for op in i["ops"] if op[0] == "set"}
        for f in os.listdir(self.hold) if os.path.isdir(self.hold) else []:
            if f not in keep:
                os.remove(os.path.join(self.hold, f))

    def decide(self, take=(), leave=()):
        """The owner's answer. -> [what couldn't be taken, and why]"""
        if self.conf()["role"] != "home":
            raise ValidationError("this is decided on the home server")
        wrong = []
        with self.lock:
            w = self._waiting()
            left, refused = [], list(w["refused"])
            for it in w["items"]:
                if it["id"] in take:
                    try:
                        self._take(it)
                        continue
                    except (ValidationError, OSError) as e:
                        wrong.append(str(e))
                elif it["id"] in leave:
                    refused.append(it["id"])
                    continue
                left.append(it)
            _write(self.wait_path, {**w, "items": left, "refused": sorted(set(refused))})
        return wrong

    def _take(self, it):
        if it["doc"] == "media":
            for op in it["ops"]:
                if op[0] == "del":
                    self.media.drop(op[1][0])
                    continue
                p = os.path.join(self.hold, op[2].split(":")[0])
                if not os.path.exists(p):
                    raise ValidationError(f"{op[1][0]} hasn't arrived yet, try again in a minute")
                with open(p, "rb") as f:
                    self.media.put(op[1][0], f.read(), op[2])
            return
        d = self.docs.get(it["doc"])
        if not d or d.oneway:
            raise ValidationError(f"unknown document {it['doc']!r}")
        with d.lock:
            old = d.read()
            new, lost = patch(old, it["ops"])
            if lost:
                raise ValidationError(f"{words(it, old, self.names())['title']}: that was deleted here meanwhile")
            rec = look(new, it["at"])
            if isinstance(rec, dict) and isinstance(rec.get("rev"), int):
                # an editor that is open on the old one has to notice
                rec["rev"] = max(rec["rev"], (look(old, it["at"]) or {}).get("rev") or 0) + 1
                rec["saved"] = time.time()
            d.write(new)
        self.changed(it["doc"], old, new)

    # -- the show server's side --

    def _ask(self, c, **q):
        q["n"] = secrets.token_hex(8)
        r = urllib.request.Request(c["peer"] + PATH, data=_seal(c["key"], q, "show"),
                                   headers={"Content-Type": "application/octet-stream"})
        # never through a proxy: this is the machine in the next rack
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=TIMEOUT) as f:
            a = _open(c["key"], f.read(), "home")
        if a.get("n") != q["n"]:
            raise PermissionError("that was the answer to something else")
        return a

    def round(self):
        """Ask home once, and act on it."""
        c = self.conf()
        if c["role"] != "show":
            return
        self.last_try = time.time()
        try:
            self._sync(c)
        except Exception as e:
            self.error = "the home server refused the key" if getattr(e, "code", None) == 403 else \
                str(getattr(e, "reason", None) or e) or type(e).__name__
            if not self.active and time.time() - (self.last_ok or self.since) > AWAY:
                self._charge(True)
            return
        self.error, self.last_ok = None, time.time()

    def _charge(self, on):
        self.active = on
        _write(self.base_path, {**_read(self.base_path, {}), "active": on})
        print("[two servers] " + ("home doesn't answer, this server is in charge now" if on else
                                  "home is there, this server is on standby"), flush=True)
        if not on:
            self.standby()

    def _sync(self, c):
        with self.lock:
            base = _read(self.base_path, {})
            a = self._ask(c, do="sync", tag=base.get("tag"), active=self.active)
            theirs = a.get("docs") or base["docs"]
            # the first time there is no base: home's version it is, all of it
            was = base.get("docs") or None
            done = dict(was or {})
            refused, waiting = set(a["refused"]), []
            for n, t in theirs.items():
                d = self.docs.get(n)
                if n != "media" and not d:
                    continue                      # home runs a newer version
                mine = d.read() if d else self.media.read()
                own = items(n, was.get(n, t), mine) if was and not (d and d.oneway) else []
                own = [i for i in own if i["id"] not in refused]
                if d:
                    new, lost = patch(t, [op for i in own for op in i["ops"]])
                    for op in lost:
                        print(f"[two servers] {n}: {op[1]} is gone at home, the change to it is dropped", flush=True)
                    # not only when it differs: rev and the like come along, too
                    if new != mine:
                        with d.lock:
                            if d.read() != mine:
                                raise RuntimeError(f"somebody is changing {n} right now")
                            d.write(new)
                        self.changed(n, mine, new)
                else:
                    self._files(c, t, mine, {op[1][0] for i in own for op in i["ops"]}, (was or {}).get(n, {}))
                if done.get(n) != t:
                    # at once: if this stops halfway, home's news must not look like changes made here
                    done[n] = t
                    _write(self.base_path, {"tag": None, "docs": done, "active": self.active})
                waiting += items(n, t, new if d else self.media.read()) if not (d and d.oneway) else []
            _write(self.base_path, {"tag": a["tag"], "docs": theirs, "active": self.active})
            if self.active:
                self._charge(False)
                self._ask(c, do="sync", tag=a["tag"], active=False)
            if a["refused"] or sorted(i["id"] for i in waiting) != a["got"]:
                for i in waiting:
                    for op in i["ops"] if i["doc"] == "media" else []:
                        if op[0] == "set":
                            self._ask(c, do="put", data=base64.b64encode(self.media.bytes(op[1][0])).decode())
                self._ask(c, do="items", items=waiting)
            self.waiting = len(waiting)

    def _files(self, c, theirs, mine, own, was):
        """Fetch what is new or different at home, and drop what home dropped."""
        for rel, mark in theirs.items():
            if rel not in own and mine.get(rel) != mark:
                self.media.put(rel, base64.b64decode(self._ask(c, do="get", file=rel)["data"]), mark)
        for rel in mine:
            if rel not in theirs and rel not in own and (rel in was or not was):
                self.media.drop(rel)

    waiting = 0

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="two servers", daemon=True)
        self._thread.start()

    def _loop(self):
        while True:
            self._kick.clear()
            try:
                self.round()
            except Exception as e:
                print(f"[two servers] {type(e).__name__}: {e}", flush=True)
            self._kick.wait(EVERY)

    # -- for the page --

    def status(self):
        c = self.conf()
        out = {"role": c["role"], "peer": c["peer"], "last_ok": self.last_ok, "error": self.error}
        if c["role"] == "show":
            return {**out, "active": self.active, "waiting": self.waiting}
        if c["role"] == "home":
            w = self._waiting()
            have, names, its = {}, self.names(), []
            for it in w["items"]:
                if it["doc"] not in have:
                    d = self.docs.get(it["doc"])
                    have[it["doc"]] = d.read() if d else self.media.read()
                its.append({"id": it["id"], **words(it, have[it["doc"]], names)})
            seen = self.last_ok or w["t"]
            out |= {"last_ok": seen, "there": bool(self.last_ok and time.time() - self.last_ok < AWAY),
                    "waiting": len(its), "items": its}
        return out
