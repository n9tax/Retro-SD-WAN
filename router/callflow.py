"""What happens to a call in the phone system: ring groups, menus and mailboxes.
Checks what was typed, and writes it as Asterisk's dial plan. pbx.py keeps the
record and loads the result.

Where a call goes next (`then`, a menu key) is one of
  "5910"     any number a phone here could dial
  "vm:5910"  that mailbox
  "hangup", and in a menu "again" (hear it once more)
A line, group or menu that something still points at can't be removed."""
import os
import re

from router.callaudit import Pattern
from router.generate import ValidationError

MAX_MEMBERS, MAX_HOPS, MENU_TRIES = 30, 12, 3
KEYS = "1234567890*#"


def text(value, what, most=40):
    """A name or note. These end up in Asterisk's files, where ; and [ mean something."""
    t = " ".join(str(value or "").split())
    if len(t) > most or not re.fullmatch(r"[\w .,'()&/+:-]*", t, re.A):
        raise ValidationError(f"{what}: up to {most} plain letters, digits and . , ' ( ) & / + : -")
    return t


def number(value, what="a line's number"):
    n = str(value or "").strip()
    if not re.fullmatch(r"\d{2,6}", n):
        raise ValidationError(f"{n or 'the number'!r}: {what} is 2 to 6 digits")
    if n in ("911", "112", "933"):
        raise ValidationError(f"{n} is for emergencies, it can't be used here")
    return n


def seconds(value, default, low, high, what):
    v = default if value in (None, "") else value
    if not str(v).isdigit() or not low <= int(v) <= high:
        raise ValidationError(f"{what}: {low} to {high} seconds")
    return int(v)


def pin(value):
    p = str(value or "").strip()
    if not re.fullmatch(r"\d{4,10}", p) or len(set(p)) == 1 or p in "0123456789":
        raise ValidationError("a mailbox PIN is 4 to 10 digits, and not 1111 or 1234")
    return p


def zone(value):
    z = str(value or "")
    return z if re.fullmatch(r"[A-Za-z]+(/[A-Za-z0-9_+-]+){0,2}", z) and os.path.exists("/usr/share/zoneinfo/" + z) else ""


def _routed(routes, n):
    return any(Pattern(r["pattern"] + "$").match(n) for r in routes)


def clean(out, data, taken):
    """Adds groups, menus, boxes and greetings to `out`, which has lines and routes."""
    out["greetings"] = []
    for g in data.get("greetings", []):
        if not re.fullmatch(r"\d{1,6}", str(g.get("id"))):
            raise ValidationError("bad greeting")
        out["greetings"].append({"id": str(g["id"]), "name": text(g.get("name"), "name") or f"Greeting {g['id']}",
                                 "text": " ".join(str(g.get("text") or "").split())[:1000]})
    have_greetings = {g["id"] for g in out["greetings"]}
    out["boxes"], boxes = [], set()
    for b in data.get("boxes", []):
        n = number(b.get("box"), "a mailbox")
        if n in boxes:
            raise ValidationError(f"there already is a mailbox {n}")
        boxes.add(n)
        out["boxes"].append({"box": n, "name": text(b.get("name"), "name").replace(",", " ") or f"Mailbox {n}",
                             "pin": pin(b.get("pin"))})
    out["boxes"].sort(key=lambda b: (len(b["box"]), b["box"]))

    def own(item, what):
        n = number(item.get("ext"), f"a {what}'s number")
        if n in taken:
            raise ValidationError(f"{n} is taken by {taken[n]}")
        taken[n] = f"{what} {n}"
        return n
    groups = [(own(g, "group"), g) for g in data.get("groups", [])]
    menus = [(own(m, "menu"), m) for m in data.get("menus", [])]
    phones = {l["ext"] for l in out["lines"] if l["kind"] == "phone"}

    def dest(v, who, more=()):
        v = str(v or "").strip()
        if v == "hangup" or v in more:
            return v
        if v.startswith("vm:"):
            if v[3:] not in boxes:
                raise ValidationError(f"{who} goes to mailbox {v[3:]}, which isn't there")
        elif not re.fullmatch(r"\d{2,15}", v) or not (v in taken or _routed(out["routes"], v)):
            raise ValidationError(f"{who} goes to {v or 'nothing'}, which isn't a number here and fits no dial pattern")
        return v

    for l in out["lines"]:
        if l["kind"] == "phone":
            l["secs"] = seconds(l.get("secs"), 25, 5, 120, f"line {l['ext']} rings")
            l["then"] = "" if l.get("then") in (None, "", "hangup") else dest(l["then"], f"line {l['ext']}")
    out["groups"] = []
    for n, g in groups:
        who, members = f"group {n}", []
        for m in g.get("members") or []:
            m = str(m).strip()
            if m in taken and m not in phones:
                raise ValidationError(f"{who} can't ring {taken[m]}, only phones and numbers that fit a dial pattern")
            if m not in taken and (not re.fullmatch(r"\d{2,15}", m) or not _routed(out["routes"], m)):
                raise ValidationError(f"{who} rings {m}, which isn't a phone here and fits no dial pattern")
            if m not in members:
                members.append(m)
        if not 1 <= len(members) <= MAX_MEMBERS:
            raise ValidationError(f"{who}: 1 to {MAX_MEMBERS} numbers to ring")
        out["groups"].append({"ext": n, "name": text(g.get("name"), "name") or f"Group {n}", "members": members,
                              "turns": bool(g.get("turns")), "music": bool(g.get("music")),
                              "secs": seconds(g.get("secs"), 25, 5, 300, f"{who} rings"),
                              "then": dest(g.get("then") or "hangup", who)})
    out["menus"] = []
    for n, m in menus:
        who, keys = f"menu {n}", {}
        for k, v in (m.get("keys") or {}).items():
            if len(str(k)) != 1 or str(k) not in KEYS:
                raise ValidationError(f"{who}: {k!r} isn't a key")
            keys[str(k)] = dest(v, f"{who}, key {k},", ("again",))
        greet = str(m.get("greeting") or "")
        if greet and greet not in have_greetings:
            raise ValidationError(f"{who}: that greeting isn't there")
        out["menus"].append({"ext": n, "name": text(m.get("name"), "name") or f"Menu {n}", "greeting": greet,
                             "keys": {k: keys[k] for k in KEYS if k in keys}, "dial": bool(m.get("dial")),
                             "wait": seconds(m.get("wait"), 5, 0, 30, f"{who} waits"),
                             "then": dest(m.get("then") or "hangup", who, ("again",))})
    out["groups"].sort(key=lambda g: (len(g["ext"]), g["ext"]))
    out["menus"].sort(key=lambda g: (len(g["ext"]), g["ext"]))
    out["zone"] = zone(data.get("zone"))


def renumber(d, old, new):
    """Something got another number: whatever pointed at it follows."""
    if old == new:
        return
    f = lambda v: new if v == old else v            # noqa: E731
    for x in d.get("lines", []) + d.get("groups", []) + d.get("menus", []):
        if x.get("then"):
            x["then"] = f(x["then"])
        if "members" in x:
            x["members"] = [f(m) for m in x["members"]]
        if "keys" in x:
            x["keys"] = {k: f(v) for k, v in x["keys"].items()}


# ---------------- the dial plan ----------------

def short(r):
    """May a stranger in a menu dial this? Only numbers that stay in the house."""
    size = len(re.sub(r"\[[^\]]*\]", "x", r["pattern"]))
    return not r["pattern"].endswith("T") and size <= 6 and size - r["strip"] + len(r["add"]) <= 6


def _go(v, again=""):
    if v == "again":
        return [again]
    if v == "hangup" or not v:
        return ["Hangup()"]
    if v.startswith("vm:"):
        return [f"VoiceMail({v[3:]}@pbx," + '${IF($["${DIALSTATUS}"="BUSY"]?b:u)})', "Hangup()"]
    return [f"Goto(pbx-phones,{v},1)"]


def _exten(name, steps):
    return f"exten => {name},1,{steps[0]}\n" + "".join(
        f" same => n{s}\n" if s.startswith("(") else f" same => n,{s}\n" for s in steps[1:])


_GUARD = ["Set(__PXHOPS=$[0${PXHOPS}+1])",              # a group and a menu that point at each other
          f"ExecIf($[${{PXHOPS}}>{MAX_HOPS}]?Hangup())"]


def line_steps(l):
    return [f"Dial(PJSIP/{l['ext']},{l['secs']})"] + (_GUARD if l["then"] else []) + _go(l["then"])


def check_steps(boxes):
    """The number to hear one's messages: knows whose phone it is, still asks the PIN."""
    mine = [f'$["${{CALLERID(num)}}"="{b["box"]}"]' for b in boxes]
    return ["Answer()", "Wait(1)", "Set(PXBOX=)"] + [
        f"ExecIf({m}?Set(PXBOX={b['box']}))" for m, b in zip(mine, boxes)] + [
        "VoiceMailMain(${PXBOX}@pbx)", "Hangup()"]


def render(d, greetings):
    """-> (extensions to go in pbx-lines, contexts of their own)"""
    lines, own = "", ""
    phones = {l["ext"] for l in d["lines"] if l["kind"] == "phone"}
    off = {l["ext"] for l in d["lines"] if l["off"]}
    for g in d["groups"]:
        ring = [f"PJSIP/{m}" if m in phones else f"Local/{m}@pbx-routes" for m in g["members"] if m not in off]
        opts = "m" if g["music"] else "r"
        steps = list(_GUARD) + (["Answer()"] if g["music"] else [])
        if ring:
            steps += [f"Dial({x},{g['secs']},{opts})" for x in (ring if g["turns"] else ["&".join(ring)])]
        lines += _exten(g["ext"], steps + _go(g["then"]))
    for m in d["menus"]:
        n = f"pbx-menu-{m['ext']}"
        lines += _exten(m["ext"], [f"Goto({n},s,1)"])
        own += f"\n[{n}]\n" + _exten("s", _GUARD + [
            "Answer(500)", "Set(TIMEOUT(digit)=2)", "Set(PXTRY=0)", "(ask),Set(PXTRY=$[${PXTRY}+1])",
            f"ExecIf($[${{PXTRY}}>{MENU_TRIES}]?Hangup())",
            f"Background({greetings}/{m['greeting']})" if m["greeting"] else "Playback(beep)",
            f"WaitExten({m['wait']})" if m["wait"] else "Goto(t,1)"])
        for k, v in m["keys"].items():
            own += _exten(k, _go(v, "Goto(s,ask)"))
        own += _exten("t", _go(m["then"], "Goto(s,ask)")) + _exten("i", ["Playback(pbx-invalid)", "Goto(s,ask)"])
        if m["dial"]:
            own += "include => pbx-lines\ninclude => pbx-short\n"
    return lines, own


def voicemail_conf(d):
    out = ""
    if d["zone"]:
        out += f"[zonemessages]\nhere={d['zone']}|'vm-received' Q 'digits/at' IMp\n"
    return out + "\n[pbx]\n" + "".join(
        f"{b['box']} => {b['pin']},{b['name']}{',,,tz=here' if d['zone'] else ''}\n" for b in d["boxes"])
