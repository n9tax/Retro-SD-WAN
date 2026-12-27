"""Show maps: floor plans whose tables light up with their phone lines.

A map is in inches, x to the right and y down:
  {id, name, rev,
   pods:   [{id, name, prefix, x, y}],              x, y: where the name goes
   tables: [{id, x, y, w, h, label, pod, number}],  number None: prefix + label
            fed (if set): what its phone hangs on instead of a NID, then None means no number
            lines (with fed): numbers of the lines on that phone; a call on any of them lights the table
   walls:  [[[x, y], ...], ...],                    doors too, arcs as short lines
   texts:  [{x, y, size, text}],
   nodes, cables:  the wiring, see static/wiring.js}

drawings()  a CAD file (DXF) -> the floor plans in it, as maps without id
check()     a map as it came from the browser -> a clean one, or ValidationError
number_of() the phone number of a table
Store       data/showmap.json
No Flask in here."""
import json
import math
import os
import re
import threading
import time
from collections import Counter

from router.generate import ValidationError

KEYPAD = {c: d for d, cs in {"2": "ABC", "3": "DEF", "4": "GHI", "5": "JKL", "6": "MNO",
                             "7": "PQRS", "8": "TUV", "9": "WXYZ"}.items() for c in cs}


class Newer(ValidationError):
    """Somebody saved this map since the editor opened it."""


# ---------- numbers ----------

def dialed(name):
    """The first two letters on a phone's keypad: IBM -> 42."""
    return "".join(KEYPAD.get(c, c if c.isdigit() else "") for c in (name or "").upper().replace(" ", ""))[:2]


def prefix_for(name, lines=()):
    """A pod's first digits. lines: [(number, description)] of the routers; how
    they call the pod's tables wins, because two pods can start alike."""
    name = (name or "").strip().upper()
    seen = Counter(n[:-2] for n, d in lines if name and len(n) > 2 and n.isdigit()
                   and re.match(rf"{re.escape(name)}\b", (d or "").strip().upper()))
    return seen.most_common(1)[0][0] if seen else dialed(name)


def number_of(table, pods):
    if table.get("number") is not None:
        return table["number"]
    if table.get("fed"):
        return ""
    prefix = (pods.get(table.get("pod")) or {}).get("prefix")
    label = str(table.get("label") or "")
    return f"{prefix}{int(label):02d}" if prefix and label.isdigit() else ""


def numbers_on(tables, pods):
    """Every number that lights one of these tables."""
    return ({number_of(t, pods) for t in tables} | {n for t in tables for n in t.get("lines") or []}) - {""}


# ---------- checking what the browser sends ----------

def _num(v, lo=-1e6, hi=1e6):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise ValidationError("the map has a position or size that isn't a sensible number")
    return round(v, 2)


def _text(v, most):
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()[:most]


def _digits(v, what):
    v = _text(v, 16)
    if not re.fullmatch(r"[\d*#]*", v):
        raise ValidationError(f"{what}: only digits, * and #")
    return v


def _one_of(v, what):
    if v not in what:
        raise ValidationError("the map's wiring is damaged")
    return v


def _jack(j):
    out = {"table": _text(j["table"], 40), "on": _one_of(j["on"], ("red", "blue")), "pos": int(_num(j["pos"], 1, 4))}
    if j.get("at"):                      # where its line meets the table, from the table's middle
        x, y = j["at"]
        out["at"] = [_num(x), _num(y)]
    return out


def _node(n):
    """The rack, a distribution block or a NID."""
    feeds, jacks = n.get("feeds") or [], n.get("jacks") or []
    if len(feeds) > 8 or len(jacks) > 4:
        raise ValidationError("a NID has four phone jacks, and a block takes lines from at most 8 places")
    if not all(re.fullmatch(r"\d+(/\d+)*", _text(f["port"], 16)) for f in feeds):
        raise ValidationError("a block's first port has to look like 2/0")
    return {"id": _text(n["id"], 40), "kind": _one_of(n["kind"], ("rack", "block", "nid")), "name": _text(n.get("name"), 40),
            "x": _num(n["x"]), "y": _num(n["y"]), "bond": bool(n.get("bond")), "note": _text(n.get("note"), 200),
            "feeds": [{"router": _text(f["router"], 40), "port": _text(f["port"], 16), "count": int(_num(f["count"], 1, 96))} for f in feeds],
            "jacks": [_jack(j) for j in jacks]}


def check(m):
    if not isinstance(m, dict):
        raise ValidationError("that's not a map")
    lists = {k: m.get(k) or [] for k in ("pods", "tables", "walls", "texts", "nodes", "cables")}
    if any(not isinstance(v, list) for v in lists.values()) or sum(map(len, lists.values())) > 6000:
        raise ValidationError("the map is too big or damaged")
    try:
        pods = [{"id": _text(p["id"], 40), "name": _text(p.get("name"), 40), "prefix": _digits(p.get("prefix"), "a pod's first digits"),
                 "x": _num(p["x"]), "y": _num(p["y"])} for p in lists["pods"]]
        tables = [{"id": _text(t["id"], 40), "x": _num(t["x"]), "y": _num(t["y"]), "w": _num(t["w"], 6, 2400),
                   "h": _num(t["h"], 6, 2400), "label": _text(t.get("label"), 12), "pod": _text(t.get("pod"), 40) or None,
                   "number": None if t.get("number") is None else _digits(t["number"], "a table's number")}
                  for t in lists["tables"]]
        for t, raw in zip(tables, lists["tables"]):
            if fed := _text(raw.get("fed"), 20):
                t["fed"] = fed
                if lines := [_digits(n, "a line") for n in (raw.get("lines") or [])[:12]]:
                    t["lines"] = lines
        walls = [[[_num(x), _num(y)] for x, y in w][:2000] for w in lists["walls"]]
        texts = [{"x": _num(t["x"]), "y": _num(t["y"]), "size": _num(t.get("size", 12), 1, 600),
                  "text": _text(t.get("text"), 200)} for t in lists["texts"]]
        nodes = [_node(n) for n in lists["nodes"]]
        stock = sorted({int(_num(s, 1, 1000)) for s in (m.get("stock") or [])[:20]})
        cables = [{"id": _text(c["id"], 40), "kind": _one_of(c["kind"], ("rj21", "red", "blue")), "a": _text(c["a"], 40),
                   "b": _text(c["b"], 40), "via": [[_num(x), _num(y)] for x, y in c.get("via") or []][:200],
                   "first": None if c.get("first") is None else int(_num(c["first"], 1, 997))} for c in lists["cables"]]
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        if isinstance(e, ValidationError):
            raise
        raise ValidationError("the map is damaged") from e
    for what, ids in (("pods", pods), ("tables", tables), ("NIDs or blocks", nodes), ("cables", cables)):
        if len({x["id"] for x in ids}) != len(ids) or not all(x["id"] for x in ids):
            raise ValidationError(f"two {what} have the same id")
    known = {p["id"] for p in pods}
    for t in tables:
        t["pod"] = t["pod"] if t["pod"] in known else None
    known, ends = {t["id"] for t in tables}, {n["id"] for n in nodes}
    for n in nodes:
        n["jacks"] = [j for j in n["jacks"] if j["table"] in known]
    cables = [c for c in cables if c["a"] in ends and c["b"] in ends and c["a"] != c["b"]]
    name = _text(m.get("name"), 80)
    if not name:
        raise ValidationError("give the map a name")
    return {"name": name, "pods": pods, "tables": tables, "walls": [w for w in walls if len(w) > 1],
            "texts": [t for t in texts if t["text"]], "nodes": nodes, "cables": cables, "stock": stock}


# ---------- the store ----------

class Store:
    """One file with a list of things to edit, each with its rev. phonebook.py has another."""
    KEY, WHAT, FIRST = "maps", "map", "m"
    check = staticmethod(check)

    @staticmethod
    def brief(m):
        return {"id": m["id"], "name": m["name"], "tables": len(m["tables"])}

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()

    def _load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {self.KEY: []}

    def _keep(self, d):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, self.path)

    def list(self):
        return [self.brief(m) for m in self._load()[self.KEY]]

    def get(self, mid=None):
        """That map, or the one saved last."""
        maps = self._load()[self.KEY]
        if mid:
            return next((m for m in maps if m["id"] == mid), None)
        return max(maps, key=lambda m: m.get("saved", 0), default=None)

    def save(self, m, mid=None, rev=0):
        """-> the stored map. rev: the one the editor started from."""
        m = self.check(m)
        with self.lock:
            d = self._load()
            old = next((x for x in d[self.KEY] if x["id"] == mid), None) if mid else None
            if mid and not old:
                raise ValidationError(f"this {self.WHAT} was deleted meanwhile; save it under a new name")
            if old and old["rev"] != rev:
                raise Newer(f"somebody else saved this {self.WHAT} meanwhile")
            if any(x["name"].lower() == m["name"].lower() and x is not old for x in d[self.KEY]):
                raise ValidationError(f"there is already a {self.WHAT} called {m['name']}")
            new = {"id": mid or f"{self.FIRST}{int(time.time() * 1000):x}", "rev": (old["rev"] if old else 0) + 1, "saved": time.time(), **m}
            d[self.KEY] = [new if x is old else x for x in d[self.KEY]] if old else d[self.KEY] + [new]
            self._keep(d)
        return new

    def delete(self, mid):
        with self.lock:
            d = self._load()
            left = [m for m in d[self.KEY] if m["id"] != mid]
            if len(left) == len(d[self.KEY]):
                raise ValidationError(f"no such {self.WHAT}")
            self._keep({**d, self.KEY: left})

    def numbers(self):
        """Every number on any map."""
        out = set()
        for m in self._load()["maps"]:
            pods = {p["id"]: p for p in m["pods"]}
            out |= numbers_on(m["tables"], pods)
        return out


# ---------- reading a CAD drawing (DXF, the text kind) ----------

APART = 120              # inches of nothing between two plans in one file
POD_GAP = 36             # tables closer than this belong together


def _entities(text):
    lines = text.splitlines()
    section, cur = None, None
    for i in range(0, len(lines) - 1, 2):
        try:
            code = int(lines[i])
        except ValueError:
            raise ValidationError("this isn't a DXF drawing in text form (save it as ASCII DXF)") from None
        v = lines[i + 1].strip()
        if code == 0:
            if cur and section == "ENTITIES":
                yield cur
            cur, section = (v, []), ("?" if v == "SECTION" else section)
        elif cur:
            if section == "?" and code == 2:
                section = v
            cur[1].append((code, v))
    if cur and section == "ENTITIES":
        yield cur


def _first(d, code, default=None):
    v = next((v for c, v in d if c == code), None)
    return default if v is None else (float(v) if 10 <= code < 60 else v)


def _arc(cx, cy, r, a0, a1):
    n = max(2, math.ceil(abs(a1 - a0) / (math.pi / 16)))
    return [[cx + r * math.cos(a0 + (a1 - a0) * i / n), cy + r * math.sin(a0 + (a1 - a0) * i / n)] for i in range(n + 1)]


def _bulge(p, q, b):
    """The points after p on the arc to q; b = tan(quarter of its angle)."""
    dx, dy = q[0] - p[0], q[1] - p[1]
    chord = math.hypot(dx, dy)
    if not b or not chord:
        return [q]
    k = (1 / b - b) / 4                                   # centre: this far left of the middle, in chords
    cx, cy = (p[0] + q[0]) / 2 - dy * k, (p[1] + q[1]) / 2 + dx * k
    a0 = math.atan2(p[1] - cy, p[0] - cx)
    return _arc(cx, cy, math.hypot(p[0] - cx, p[1] - cy), a0, a0 + 4 * math.atan(b))[1:-1] + [q]


def _plain(s):
    """MTEXT without its formatting codes."""
    s = re.sub(r"\\[Pp]", " ", s)
    s = re.sub(r"\\[ACcFfHQTWp][^;\\{}]*;", "", s)
    s = re.sub(r"\\[LlOoKk]|[{}]", "", s)
    s = re.sub(r"%%[dD]", "°", s)
    return re.sub(r"\s+", " ", s.replace("\\", "")).strip()


def _shapes(text):
    """-> [(kind, box, data)] with kind table, line or text; y still upwards"""
    for kind, d in _entities(text):
        if re.search(r"(?i)dimension", str(_first(d, 8, ""))):
            continue
        try:
            if kind in ("TEXT", "MTEXT"):
                s = _plain("".join(v for c, v in d if c in (3, 1)) if kind == "MTEXT" else _first(d, 1, ""))
                size, x, y = _first(d, 40, 1.0), _first(d, 10, 0.0), _first(d, 20, 0.0)
                spot = int(_first(d, 71, "7")) if kind == "MTEXT" else 7
                wide = len(s) * size * .8                 # x, y: where the middle of it is
                x += {0: -wide / 2, 1: wide / 2}.get(spot % 3, 0)
                y += {0: -size / 2, 2: size / 2}.get((spot - 1) // 3, 0)
                if s:
                    yield "text", (x, y, x, y), {"x": x, "y": y, "size": size, "text": s}
                continue
            if kind == "LINE":
                pts = [[_first(d, 10), _first(d, 20)], [_first(d, 11), _first(d, 21)]]
            elif kind in ("ARC", "CIRCLE"):
                a0, a1 = (math.radians(_first(d, c)) for c in (50, 51)) if kind == "ARC" else (0, 2 * math.pi)
                pts = _arc(_first(d, 10), _first(d, 20), _first(d, 40), a0, a1 if a1 > a0 else a1 + 2 * math.pi)
            elif kind == "LWPOLYLINE":
                corners = []
                for c, v in d:
                    if c == 10:
                        corners.append([float(v), 0.0, 0.0])
                    elif c in (20, 42) and corners:
                        corners[-1][1 if c == 20 else 2] = float(v)
                if len(corners) < 2:
                    continue
                if int(_first(d, 70, "0")) & 1:
                    corners.append(corners[0])
                pts = [corners[0][:2]]
                for p, q in zip(corners, corners[1:]):
                    pts += _bulge(p[:2], q[:2], p[2])
            else:
                continue
        except (TypeError, ValueError):
            continue                                      # one odd thing doesn't spoil the drawing
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        box = (min(xs), min(ys), max(xs), max(ys))
        w, h = box[2] - box[0], box[3] - box[1]
        square = len(pts) == 5 and pts[0] == pts[4] and all(
            min(abs(x - box[0]), abs(x - box[2])) < .5 and min(abs(y - box[1]), abs(y - box[3])) < .5 for x, y in pts)
        if square and 18 <= min(w, h) <= 48 and 47 <= max(w, h) <= 145:
            yield "table", box, None
        else:
            yield "line", box, pts


def _groups(boxes, gap):
    """Which boxes are within `gap` of each other, directly or through others. -> [[index, ...], ...]"""
    group = list(range(len(boxes)))

    def root(i):
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i
    order = sorted(range(len(boxes)), key=lambda i: boxes[i][0])
    for n, i in enumerate(order):
        a = boxes[i]
        for j in order[n + 1:]:
            b = boxes[j]
            if b[0] > a[2] + gap:
                break
            if b[1] <= a[3] + gap and a[1] <= b[3] + gap:
                group[root(j)] = root(i)
    out = {}
    for i in range(len(boxes)):
        out.setdefault(root(i), []).append(i)
    return list(out.values())


def _around(boxes):
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def drawings(text, lines=()):
    """-> the floor plans in the file, the one with most tables first. lines:
    see prefix_for()."""
    shapes = list(_shapes(text))
    solid = [s for s in shapes if s[0] != "text"]
    notes = [s[2] for s in shapes if s[0] == "text"]
    out = []
    for g in _groups([s[1] for s in solid], APART):
        part = [solid[i] for i in g]
        tables = list({tuple(round(v) for v in s[1]): s[1] for s in part if s[0] == "table"}.values())
        if not tables:
            continue
        x0, y0, x1, y1 = _around([s[1] for s in part])
        inside = [n for n in notes if x0 <= n["x"] <= x1 and y0 <= n["y"] <= y1]
        above = [n for n in notes if x0 <= n["x"] <= x1 and y1 < n["y"] < y1 + 200]
        title = max(above, key=lambda n: n["size"], default=None)
        X, Y = (lambda x: round(x - x0, 2)), (lambda y: round(y1 - y, 2))
        used, pods, placed = set(), [], []
        for gi, tg in enumerate(sorted(_groups(tables, POD_GAP), key=lambda q: _around([tables[i] for i in q])[0])):
            bx = _around([tables[i] for i in tg])
            names = [n for n in inside if bx[0] <= n["x"] <= bx[2] and bx[1] <= n["y"] <= bx[3]
                     and re.search(r"[A-Za-z]", n["text"]) and n["size"] >= 15]
            name = max(names, key=lambda n: n["size"], default=None)
            pod = None
            if name:
                used.add(id(name))
                pod = f"p{gi + 1}"
                pods.append({"id": pod, "name": name["text"], "prefix": prefix_for(name["text"], lines),
                             "x": X(name["x"]), "y": Y(name["y"])})
            for i in tg:
                t = tables[i]
                label = next((n for n in inside if t[0] <= n["x"] <= t[2] and t[1] <= n["y"] <= t[3]
                              and re.fullmatch(r"\d{1,3}", n["text"])), None)
                if label:
                    used.add(id(label))
                placed.append({"id": f"t{len(placed) + 1}", "x": X(t[0]), "y": Y(t[3]), "w": round(t[2] - t[0], 2),
                               "h": round(t[3] - t[1], 2), "label": label["text"] if label else "", "pod": pod, "number": None})
        out.append({
            "name": title["text"] if title else f"Drawing {len(out) + 1}", "pods": pods, "tables": placed,
            "walls": [[[X(x), Y(y)] for x, y in s[2]] for s in part if s[0] == "line"],
            "texts": [{"x": X(n["x"]), "y": Y(n["y"]), "size": round(n["size"], 1), "text": n["text"]} for n in inside
                      if id(n) not in used and n["size"] >= 9 and not re.fullmatch(r"\d+ tables?", n["text"])]})
    if not out:
        raise ValidationError("no tables found: they have to be closed rectangles, 18 to 48 by 48 to 144 inches")
    return sorted(out, key=lambda m: -len(m["tables"]))
