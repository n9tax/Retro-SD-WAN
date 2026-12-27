"""Telephone directories to edit and print (the page: /directory).

A directory is what is on the paper:
  {id, name, rev, intro, columns: 1-3, size: "small" | "normal" | "large",
   sections: [{id, title, note, wide, kind: "list", rows: [{number, name, note}]},
              {id, title, note, wide, kind: "tables", map: a show map's id, or None: the one saved last}]}
A "tables" section holds no numbers: they come from the map, so they follow it.

check()      a directory as it came from the browser -> a clean one, or ValidationError
tables_of()  a show map -> its pods with every table's number
known()      every single number the routers and the phone system answer
Store        data/phonebook.json
No Flask in here."""
import re

from router import showmap
from router.generate import ValidationError
from router.pbx import KINDS

SIZES = ("small", "normal", "large")
SAYS = {"anac": "Reads back the number you call from", "rickroll": "Rick Astley"}      # the IVR scripts we ship


def _text(v, most, lines=False):
    v = str(v if v is not None else "")
    if lines:
        return "\n".join(re.sub(r"\s+", " ", x).strip() for x in v.splitlines()).strip()[:most]
    return re.sub(r"\s+", " ", v).strip()[:most]


def check(b):
    if not isinstance(b, dict) or not isinstance(b.get("sections") or [], list):
        raise ValidationError("that's not a directory")
    name = _text(b.get("name"), 80)
    if not name:
        raise ValidationError("give the directory a name")
    try:
        out = {"name": name, "intro": _text(b.get("intro"), 1500, True), "columns": int(b.get("columns") or 2),
               "size": b.get("size") or "normal", "sections": []}
        for s in b.get("sections") or []:
            new = {"id": _text(s["id"], 40), "title": _text(s.get("title"), 80), "note": _text(s.get("note"), 600, True),
                   "wide": bool(s.get("wide")), "kind": s.get("kind")}
            if new["kind"] == "tables":
                new["map"] = _text(s.get("map"), 40) or None
            elif new["kind"] == "list":
                rows = [{"number": _text(r.get("number"), 30), "name": _text(r.get("name"), 100), "note": _text(r.get("note"), 200)}
                        for r in s.get("rows") or []]
                new["rows"] = [r for r in rows if any(r.values())]
            else:
                raise ValidationError("the directory is damaged")
            out["sections"].append(new)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        if isinstance(e, ValidationError):
            raise
        raise ValidationError("the directory is damaged") from e
    if out["columns"] not in (1, 2, 3) or out["size"] not in SIZES:
        raise ValidationError("unknown layout")
    ids = [s["id"] for s in out["sections"]]
    if len(ids) > 60 or sum(len(s.get("rows", ())) for s in out["sections"]) > 3000:
        raise ValidationError("the directory is too big")
    if not all(ids) or len(set(ids)) != len(ids):
        raise ValidationError("two sections have the same id")
    return out


def tables_of(m):
    """-> [{"name": pod, "rows": [[table, number], ...]}], both in order"""
    pods, out = {p["id"]: p for p in m["pods"]}, {}
    for t in m["tables"]:
        number = showmap.number_of(t, pods) or " / ".join(t.get("lines") or [])
        if number:
            out.setdefault((pods.get(t["pod"]) or {}).get("name") or "", []).append([t["label"], number])
    order = lambda r: (not r[0].isdigit(), int(r[0]) if r[0].isdigit() else 0, r[0], r[1])      # noqa: E731
    return [{"name": n, "rows": sorted(rows, key=order)} for n, rows in sorted(out.items(), key=lambda x: (not x[0], x[0]))]


def known(configs, pbx, tables=()):
    """[(router's name, parsed config)], the phone system's record, the numbers of the
    tables on the maps -> [{number, what, where, special}] in dialing order.
    special: more than one plain phone line, so it belongs in a directory."""
    best = {}

    def add(rank, number, what, where, special=True):
        if number not in best or rank < best[number][0]:
            best[number] = (rank, {"number": number, "what": what, "where": where, "special": special and number not in tables})
    for name, parsed in configs:
        ports, said = {}, {}
        for p in parsed.get("dial_peers", []):
            number = (p.get("destination_pattern") or "").rstrip("$")
            if not re.fullmatch(r"[\d*#]+", number) or p.get("shutdown"):
                continue
            port, desc = p.get("port") or "", p.get("description") or ""
            if p.get("service"):
                app = p["service"].split()[0]
                add(1, number, SAYS.get(app, app), name)
            elif port and ":" not in port:
                ports.setdefault(number, set()).add(port)
                said[number] = said.get(number) or desc
            elif desc:                                     # a whole number sent on: whoever has it knows better
                add(4, number, desc, name)
        for number, on in ports.items():
            if len(on) > 1:
                add(2, number, said[number] or f"rings {len(on)} lines", f"{name}, {len(on)} lines")
            else:
                add(3, number, said[number], f"{name} {min(on)}", False)
        for d in parsed.get("ephone_dns") or []:
            if d.get("number"):
                add(3, d["number"].split()[0], d.get("name") or "", name, False)
    here = "Phone System"
    for l in pbx.get("lines") or []:
        if not l.get("off"):
            add(0, l["ext"], l.get("name") or ("" if l["kind"] == "phone" else KINDS[l["kind"]]), here, l["kind"] != "phone")
    for key, what in (("groups", "ring group"), ("menus", "menu")):
        for x in pbx.get(key) or []:
            add(0, x["ext"], x.get("name") or what, f"{here}, {what}")
    return [x for _, x in sorted(best.values(), key=lambda b: (len(b[1]["number"]), b[1]["number"]))]


class Store(showmap.Store):
    KEY, WHAT, FIRST = "books", "directory", "d"
    check = staticmethod(check)

    @staticmethod
    def brief(b):
        return {"id": b["id"], "name": b["name"]}
