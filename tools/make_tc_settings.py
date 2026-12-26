"""Builds router/tc_settings.json from the data files of 3Com's own Total Control
Manager for Windows 6.0.86 (TCM/BIN/TCM_DAT/NM060000):

    python3 tools/make_tc_settings.py .../TCM_DAT/NM060000

Each settings page of that program becomes a page here: the same groups, names,
ranges and factory defaults. Run it again instead of editing the JSON."""
import csv
import json
import os
import re
import sys

# file -> our page: (key, title, what it is indexed by)
PAGES = [
    ("HDMDS1", "t1", "T1 line", "span"),
    ("HDMGRP", "template", "Modem template", "template"),
    ("HDMCHAN", "modem", "One modem", "modem"),
    ("HDMCARD", "card", "DSP card", "slot"),
    ("NMC", "nmc", "Management card", "nmc"),
]
SKIP_GROUPS = re.compile(r"VOIP|NFAS|AutoResponse|ResponseList|Save/Restore")
SKIP_NAMES = re.compile(r"^(NMC Test|Added Cost)")


def rows(path):
    with open(path, encoding="latin1", newline="") as f:
        for r in csv.reader((x.replace("\r", "") for x in f), skipinitialspace=True):
            if r and not r[0].startswith("#"):
                yield [c.strip() for c in r]


def enum(text):
    out = []
    for part in text.split(";"):
        m = re.match(r"(-?\d+)\s+(.+)", part.strip())
        if m:
            out.append([int(m.group(1)), m.group(2).strip()])
    return out


def setting(r):
    """OI,"oid","index",rw,"Name",default,TYPE,len,"values",..."""
    s = {"oid": r[1].lstrip("."), "name": " ".join(r[4].split())}
    kind, text = r[6], r[8] if len(r) > 8 else ""
    if r[3] != "rw":
        s["ro"] = True
    if kind == "ENUM":
        s["type"], s["choices"] = "enum", enum(text)
    elif kind == "INTEGER":
        s["type"] = "int"
        m = re.search(r"\((-?\d+)\.\.(-?\d+)\)", text)
        if m:
            s["min"], s["max"] = int(m.group(1)), int(m.group(2))
    elif kind == "DisplayString":
        s["type"] = "text"
        m = re.search(r"\.\.(\d+)", text)
        s["max"] = int(m.group(1)) if m else 255
    elif kind == "IpAddress":
        s["type"] = "ip"
    else:
        s["type"] = kind
    if r[5]:
        s["default"] = int(r[5]) if re.fullmatch(r"-?\d+", r[5]) else r[5]
    s["index"] = r[2]
    return s


def main(folder):
    pages = {}
    for name, key, title, scope in PAGES:
        section, group, page = None, None, {"title": title, "scope": scope, "groups": [], "commands": []}
        for r in rows(os.path.join(folder, name + ".DAT")):
            if r[0] == "FG":
                section, group = r[1], None
            elif r[0] in ("GI", "TI"):
                group = None
                if section == "AC":
                    page["commands"].append({"oid": r[4], "group": r[2], "items": []})
                elif section in ("PS", "FL", "PF") and not SKIP_GROUPS.search(r[2]) and not SKIP_NAMES.search(r[2]):
                    group = {"name": " ".join(r[2].split()), "section": section, "settings": []}
                    if r[0] == "TI":
                        group["table"] = True
                    page["groups"].append(group)
            elif r[0] == "CO" and section == "AC":
                page["commands"][-1]["items"].append([int(r[2]), r[1]])
            elif r[0] == "OI" and group is not None:
                group["settings"].append(setting(r))
        page["groups"] = [g for g in page["groups"] if g["settings"]]
        pages[key] = page
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router", "tc_settings.json")
    with open(out, "w") as f:
        json.dump(pages, f, indent=1, ensure_ascii=False)
    for k, p in pages.items():
        n = [s for g in p["groups"] for s in g["settings"]]
        print(f"{k}: {len(p['groups'])} groups, {sum(not s.get('ro') for s in n)} settings, "
              f"{sum(bool(s.get('ro')) for s in n)} readings; types {sorted({s['type'] for s in n})}")


if __name__ == "__main__":
    main(sys.argv[1])
