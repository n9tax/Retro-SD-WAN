"""The phone system: Asterisk on this same machine, managed from here.

data/pbx.json is the record: lines (numbers that live here), routes (dial
patterns and where they go), trunks (SIP to a router) and the networks phones may
register from. Every change is rendered to two files Asterisk includes, loaded,
and checked; if Asterisk doesn't end up with it, the old files go back.

Patterns are written the Cisco way (1... or [2-4]...), but unlike on IOS the whole
number has to match. Lines win over patterns, then the most exact pattern wins."""
import copy
import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
import time

from router import callflow, ownvoice, pbxaudio, timetemp
from router.callaudit import Pattern, parse_numbers
from router.dialplan import range_to_patterns
from router.generate import ValidationError
from router.session import RouterError

KINDS = {"phone": "SIP phone", "hello": "says hello and your number", "echo": "echo test", "tone": "test tone",
         "check": "listen to voicemail", "clock": "time and temperature"}
_ANSWER = {
    "hello": ["Playback(hello-world)", "SayDigits(${CALLERID(num)})"],
    "echo": ["Playback(demo-echotest)", "Echo()"],
    "tone": ["Milliwatt()"]}
EMPTY = {"lines": [], "routes": [], "trunks": [], "networks": [], "groups": [], "menus": [], "boxes": [], "greetings": [], "zone": ""}
MAX_AT_ONCE = 200
PEER_TAGS = range(1600, 1700)           # dial peers the app makes on a router
PEER_NOTE = "Phone System (app-managed)"
_CHARS = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"


class PbxError(RouterError):
    pass


# ---------------- what a person typed ----------------

def _password(value):
    p = str(value or "")
    if not p:
        return "".join(secrets.choice(_CHARS) for _ in range(16))
    if not re.fullmatch(r"[A-Za-z0-9._-]{10,40}", p):
        raise ValidationError("a phone's password is 10 to 40 letters, digits and . _ -")
    return p


def asterisk_pattern(text):
    """'1...' -> '_1XXX'"""
    t = str(text or "").strip().rstrip("$")
    if not re.fullmatch(r"\+?(?:[0-9*#.]|\[[0-9,-]+\])*T?", t) or not t.strip("T+"):
        raise ValidationError(f"can't read the pattern {text!r}: use digits, . for any digit, [2-4] for a "
                              "choice, and T at the end for any more digits")
    out = ""
    for part in re.findall(r"\[[^\]]*\]|.", t):
        if part[0] == "[":
            inner = part[1:-1].replace(",", "")
            if not re.fullmatch(r"(?:\d-\d|\d)+", inner) or any(a > b for a, b in re.findall(r"(\d)-(\d)", inner)):
                raise ValidationError(f"can't read {part} in the pattern {text!r}")
            out += f"[{inner}]"
        else:
            out += {".": "X", "T": "."}.get(part, part)
    return "_" + out


def _slug(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:20] or "router"
    out, n = base, 2
    while out in taken:
        out, n = f"{base}-{n}", n + 1
    return out


def clean(data):
    """The whole record, checked. Raises on the first thing that's wrong."""
    out, seen = copy.deepcopy(EMPTY), set()
    for l in data.get("lines", []):
        n = callflow.number(l.get("ext"))
        if n in seen:
            raise ValidationError(f"there already is a line {n}")
        seen.add(n)
        kind = l.get("kind") or "phone"
        if kind not in KINDS:
            raise ValidationError(f"unknown kind of line {kind!r}")
        line = {"ext": n, "kind": kind, "name": callflow.text(l.get("name"), "name") or f"Line {n}",
                "note": callflow.text(l.get("note"), "note", 80), "off": bool(l.get("off"))}
        if kind == "phone":
            line.update(password=_password(l.get("password")), secs=l.get("secs"), then=l.get("then"))
        elif kind == "clock":
            timetemp.clean(line, l, callflow.text, callflow.zone)
        out["lines"].append(line)
    out["lines"].sort(key=lambda l: (len(l["ext"]), l["ext"]))
    ids = set()
    for t in data.get("trunks", []):
        name = callflow.text(t.get("name"), "router name", 30)
        if not name:
            raise ValidationError("give the router a name")
        try:
            host = str(ipaddress.IPv4Address(str(t.get("host") or "").strip()))
        except ValueError:
            raise ValidationError(f"{name}: {t.get('host') or 'nothing'!r} isn't an IP address")
        if any(o["host"] == host for o in out["trunks"]):
            raise ValidationError(f"{host} is in the list twice")
        tid = t.get("id") if re.fullmatch(r"[a-z0-9-]{1,24}", str(t.get("id") or "")) else None
        tid = tid if tid and tid not in ids else _slug(name, ids)
        ids.add(tid)
        out["trunks"].append({"id": tid, "name": name, "host": host, "device": str(t.get("device") or "")[:60]})
    pats = {}
    for r in data.get("routes", []):
        text = str(r.get("pattern") or "").strip().rstrip("$")
        pat = asterisk_pattern(text)
        if pat in pats:
            raise ValidationError(f"the pattern {text} is in the list twice")
        pats[pat] = 1
        if r.get("to") not in ids:
            raise ValidationError(f"{text}: choose where it goes")
        strip, add = r.get("strip") or 0, str(r.get("add") or "").strip()
        if not str(strip).isdigit() or int(strip) > len(re.sub(r"\[[^\]]*\]", "x", text).rstrip("T")):
            raise ValidationError(f"{text}: can't drop {strip} digits")
        if not re.fullmatch(r"\+?\d{0,12}", add):
            raise ValidationError(f"{text}: only digits can go in front")
        out["routes"].append({"pattern": text, "to": r["to"], "strip": int(strip), "add": add,
                              "note": callflow.text(r.get("note"), "note", 80)})
    for n in data.get("networks", []):
        try:
            net = ipaddress.IPv4Network(str(n).strip(), strict=False)
        except ValueError:
            raise ValidationError(f"{n!r} isn't a network like 192.0.2.0/24")
        if net.prefixlen < 16:
            raise ValidationError(f"{net} is too wide: phones may come from a /16 at most")
        if str(net) not in out["networks"]:
            out["networks"].append(str(net))
    callflow.clean(out, data, {l["ext"]: f"line {l['ext']}" for l in out["lines"]})
    return out


def numbers(d):
    """Everything here that can be dialed."""
    return [x["ext"] for x in d["lines"] + d["groups"] + d["menus"] if not x.get("off")]


# ---------------- what Asterisk reads ----------------

_HEAD = "; written by Retro SD-WAN from data/pbx.json. Changes made here are lost.\n"


def _section(name, **kv):
    return f"\n[{name}]\n" + "".join(f"{k}={v}\n" for k, v in kv.items())


def render(d, greetings="/opt/asterisk/var/greetings"):
    """-> {file name: text}"""
    p = _HEAD + "\n[pbx-acl]\ntype=acl\ndeny=0.0.0.0/0.0.0.0\n"
    for a in [t["host"] for t in d["trunks"]] + d["networks"]:
        p += f"permit={ipaddress.IPv4Network(a).with_netmask}\n"
    media = {"disallow": "all", "allow": "ulaw", "direct_media": "no", "dtmf_mode": "rfc4733"}
    for t in d["trunks"]:
        n = "trunk-" + t["id"]
        p += _section(n, type="endpoint", context=n, aors=n, identify_by="ip", **media)
        p += _section(n, type="aor", contact=f"sip:{t['host']}:5060", qualify_frequency=60)
        p += _section(n, type="identify", endpoint=n, match=t["host"])
    boxes = {b["box"] for b in d["boxes"]}
    for l in (l for l in d["lines"] if l["kind"] == "phone" and not l["off"]):
        n = l["ext"]
        # the message lamp: told to every phone, or to those that ask for it
        lamp = {"mailboxes": n + "@pbx"} if n in boxes else {}
        p += _section(n, type="endpoint", context="pbx-phones", aors=n, auth=n, identify_by="username",
                      callerid=f"\"{l['name']}\" <{n}>", rtp_symmetric="yes", force_rport="yes",
                      rewrite_contact="yes", **media, **lamp,
                      **({"mwi_subscribe_replaces_unsolicited": "yes"} if lamp else {}))
        p += _section(n, type="auth", auth_type="userpass", username=n, password=l["password"])
        p += _section(n, type="aor", max_contacts=1, remove_existing="yes", qualify_frequency=60, **lamp)

    flow, menus = callflow.render(d, greetings)
    x = _HEAD + "\n[pbx-lines]\n"
    plain = ""
    for l in d["lines"]:
        if l["off"]:
            continue
        if l["kind"] == "phone":
            steps = callflow.line_steps(l)
            plain += f"exten => {l['ext']},1,Dial(PJSIP/{l['ext']},25)\n"
        elif l["kind"] == "check":
            steps = callflow.check_steps(d["boxes"])
        elif l["kind"] == "clock":
            steps = timetemp.steps(l, greetings, d["zone"])
        else:
            steps = ["Answer()", "Wait(1)", *_ANSWER[l["kind"]], "Hangup()"]
        x += callflow._exten(l["ext"], steps)
    x += flow + "\n[pbx-routes]\n"
    near = ""
    for r in d["routes"]:
        # FILTER: a T pattern would let odd characters from the caller through to Dial
        num = r["add"] + "${FILTER(0-9*#+,${EXTEN" + (f":{r['strip']}" if r["strip"] else "") + "})}"
        one = f"exten => {asterisk_pattern(r['pattern'])},1,Dial(PJSIP/{num}@trunk-{r['to']},60)\n"
        x += one
        near += one if callflow.short(r) else ""
    x += "\n; what a phone here may dial\n[pbx-phones]\ninclude => pbx-lines\ninclude => pbx-routes\n"
    x += "\n; what a caller in a menu may dial besides: numbers that stay in the house\n[pbx-short]\n" + near
    x += menus
    # ring a phone to record a greeting; a router refuses calls without a caller's number
    me = next((l["ext"] for l in d["lines"]), "5900")
    x += ("\n[pbx-plain]\n" + plain + "include => pbx-routes\n\n[pbx-callme]\n"
          f"exten => _X.,1,Set(CALLERID(all)=\"Phone System\" <{me}>)\n same => n,Goto(pbx-plain,${{EXTEN}},1)\n"
          "\n[pbx-record]\n" + callflow._exten("s", [
              "Answer()", "Wait(1)", f"Record({greetings}/recording.wav,4,{pbxaudio.MAX_SECS},k)",
              f"Playback({greetings}/recording)", "Playback(goodbye)", "Hangup()"]))
    for t in d["trunks"]:
        # no pbx-routes: a number the router doesn't know would go round in circles
        x += f"\n; what may come in from {t['name']}\n[trunk-{t['id']}]\ninclude => pbx-lines\n"
    return {"pjsip.conf": p, "extensions.conf": x, "voicemail.conf": _HEAD + callflow.voicemail_conf(d)}


# ---------------- Asterisk itself ----------------

class Asterisk:
    def __init__(self, home="/opt/asterisk"):
        self.home = home
        self.conf = os.path.join(home, "etc", "asterisk", "asterisk.conf")
        self.app = os.path.join(home, "etc", "asterisk", "app")

    def installed(self):
        return os.path.isdir(self.app)

    def run(self, command, timeout=10):
        env = {**os.environ, "LD_LIBRARY_PATH": os.path.join(self.home, "lib")}
        try:
            p = subprocess.run([os.path.join(self.home, "sbin", "asterisk"), "-C", self.conf, "-rx", command],
                               capture_output=True, text=True, errors="replace", timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise PbxError("the phone system doesn't answer")
        except OSError as e:
            raise PbxError(f"can't start the phone system's console: {e.strerror}")
        if p.returncode or "Unable to connect to remote asterisk" in p.stdout + p.stderr:
            raise PbxError("the phone system isn't running, or this app may not talk to it")
        return p.stdout

    def write(self, files):
        for name, text in files.items():
            path = os.path.join(self.app, name)
            with open(path + ".tmp", "w") as f:
                os.chmod(path + ".tmp", 0o640)
                f.write(text)
            os.replace(path + ".tmp", path)

    def read(self, names):
        out = {}
        for n in names:
            try:
                with open(os.path.join(self.app, n)) as f:
                    out[n] = f.read()
            except FileNotFoundError:
                out[n] = _HEAD
        return out


def contacts(text):
    """`pjsip show contacts` -> {endpoint: {address, up, ms}}"""
    out = {}
    for m in re.finditer(r"^\s*Contact:\s+([\w-]+)/sips?:(?:[^@\s]*@)?([\d.]+)\S*\s+\S+\s+(\w+)\s+(\S+)", text, re.M):
        ms = float(m.group(4)) if re.fullmatch(r"\d+(\.\d+)?", m.group(4)) else None
        out[m.group(1)] = {"address": m.group(2), "up": m.group(3) == "Avail", "state": m.group(3), "ms": ms}
    return out


def channels(text):
    """`core show channels concise` -> the calls up now, one entry per leg"""
    out = []
    for l in text.splitlines():
        f = l.split("!")
        if len(f) >= 13 and f[0].startswith("PJSIP/"):
            out.append({"who": f[0][6:].rsplit("-", 1)[0], "dialed": f[2], "state": f[4], "app": f[5],
                        "caller": f[7], "secs": int(f[11]) if f[11].isdigit() else 0})
    return out


class Pbx:
    def __init__(self, path, asterisk=None, wait=6):
        self.path, self.ast, self.wait = path, asterisk or Asterisk(), wait
        var = os.path.join(self.ast.home, "var")
        self.greetings = pbxaudio.Greetings(os.path.join(var, "greetings"))
        self.speaker = pbxaudio.Speaker(os.path.join(self.ast.home, "tts"))
        self.mail = pbxaudio.Mailboxes(os.path.join(var, "spool", "asterisk", "voicemail", "pbx"), self.ast.run)
        self.own = ownvoice.Own(os.path.join(os.path.dirname(path), "clockvoice"))
        self.clock = timetemp.Clock(self, timetemp.Weather(os.path.join(os.path.dirname(path), "airports.json")))
        self.lock = threading.Lock()

    def available(self):
        return self.ast.installed()

    def read(self):
        try:
            with open(self.path) as f:
                return {**copy.deepcopy(EMPTY), **json.load(f)}
        except FileNotFoundError:
            return copy.deepcopy(EMPTY)

    def _save(self, d):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w") as f:
            os.chmod(self.path + ".tmp", 0o600)          # it holds the phones' passwords
            json.dump(d, f, indent=1)
        os.replace(self.path + ".tmp", self.path)

    def _load(self, d):
        """Make Asterisk read its files again. -> what's wrong, or None"""
        for c in ("module reload res_pjsip.so", "module reload res_pjsip_endpoint_identifier_ip.so",
                  "module reload res_pjsip_authenticator_digest.so", "voicemail reload", "dialplan reload"):
            self.ast.run(c)
        ends = {"trunk-" + t["id"] for t in d["trunks"]} | {
            l["ext"] for l in d["lines"] if l["kind"] == "phone" and not l["off"]}
        boxes = {"mailbox " + b["box"] for b in d["boxes"]}
        nums = set(numbers(d)) | {asterisk_pattern(r["pattern"]) for r in d["routes"]}
        until = time.time() + self.wait
        while True:
            got = set(re.findall(r"^\s*Endpoint:\s+([\w-]+)(?:/\S+)?\s", self.ast.run("pjsip show endpoints"), re.M))
            have = set(re.findall(r"^\s*'([^']+)' =>", self.ast.run("dialplan show pbx-lines")
                                  + self.ast.run("dialplan show pbx-routes"), re.M))
            mail = {"mailbox " + n for n in re.findall(r"^pbx\s+(\d+)\s", self.ast.run("voicemail show users"), re.M)}
            wrong = (got ^ ends) | (have ^ nums) | (mail ^ boxes)
            if not wrong:
                return None
            if time.time() > until:
                return ", ".join(sorted(wrong)[:5])
            time.sleep(0.4)

    def change(self, edit):
        """edit(record) changes it in place; checked, loaded, and only then kept."""
        with self.lock:
            new = self.read()
            edit(new)
            new = clean(new)
            files = render(new, self.greetings.folder)
            old = self.ast.read(files)
            before = self.read()
            self.ast.run("core show uptime seconds")     # not running: say so before touching anything
            try:
                self.ast.write(files)
                wrong = self._load(new)
            except (OSError, PbxError) as e:
                wrong = getattr(e, "strerror", None) or str(e)
            if wrong:
                back = "The old setup is back."
                try:
                    self.ast.write(old)
                    if self._load(before):
                        back = "Putting the old setup back didn't fully work either."
                except (OSError, PbxError):
                    back = "Putting the old setup back failed too."
                raise PbxError(f"the phone system didn't take it ({wrong}). {back}")
            self._save(new)
            return new

    # ----- lines -----
    def add_lines(self, numbers, **f):
        nums = parse_numbers(numbers)
        if not nums:
            raise ValidationError("which number?")
        if len(nums) > MAX_AT_ONCE:
            raise ValidationError(f"at most {MAX_AT_ONCE} lines at once")
        if len(nums) > 1 and f.get("password"):
            raise ValidationError("leave the password empty for several lines, each gets its own")
        name = str(f.get("name") or "").strip()
        self._airport(f)

        def edit(d):
            for n in nums:
                d["lines"].append({**f, "ext": n, "name": f"{name} {n}" if name and len(nums) > 1 else name})
        d = self.change(edit)
        self.clock.look()
        return [l for l in d["lines"] if l["ext"] in nums]

    def _airport(self, f):
        """The airport typed for a time and temperature line brings its name and time zone."""
        if f.get("kind") == "clock" and str(f.get("airport") or "").strip():
            f.update(self.clock.weather.station(f["airport"]))

    def edit_line(self, number, **f):
        """f may hold a new ext. An empty password keeps the old one; new_password=True makes one up."""
        self._airport(f)

        def edit(d):
            line = next((l for l in d["lines"] if l["ext"] == str(number)), None)
            if not line:
                raise ValidationError(f"there is no line {number}")
            if f.pop("new_password", None):
                line["password"] = ""
            if not f.get("password"):
                f.pop("password", None)
            if f.get("ext"):
                callflow.renumber(d, line["ext"], str(f["ext"]).strip())
            line.update(f)
        new = str(f.get("ext") or number).strip()
        d = self.change(edit)
        self.clock.look()
        return next(l for l in d["lines"] if l["ext"] == new)

    def remove_lines(self, exts):
        exts = {str(e) for e in exts}

        def edit(d):
            d["lines"] = [l for l in d["lines"] if l["ext"] not in exts]
        self.change(edit)

    def setup(self, **parts):
        """Replace routes, trunks or networks as a whole."""
        def edit(d):
            if "trunks" in parts:
                keep = {t.get("id") for t in parts["trunks"]}
                lost = next((r for r in parts.get("routes", d["routes"]) if r.get("to") not in keep), None)
                if lost:
                    raise ValidationError(f"the pattern {lost.get('pattern')} still goes to that router")
            d.update({k: v for k, v in parts.items() if k in ("routes", "trunks", "networks")})
        return self.change(edit)

    # ----- groups, menus, mailboxes, greetings -----
    KEY = {"groups": "ext", "menus": "ext", "boxes": "box"}

    def put(self, what, old, item, zone=None):
        """Add one (old is None) or replace the one numbered `old`."""
        key = self.KEY[what]
        item = {**item, key: str(item.get(key) or "").strip()}
        catch = item.pop("catch", False)        # a new mailbox takes its line's unanswered calls

        def edit(d):
            line = next((l for l in d["lines"] if l["ext"] == item[key] and l["kind"] == "phone"), None)
            d["zone"] = d.get("zone") or zone       # the browser's, to speak a message's time
            if catch and line and not line.get("then"):
                line["then"] = "vm:" + item[key]
            if old is None:
                d[what].append(item)
                return
            i = next((i for i, x in enumerate(d[what]) if x[key] == str(old)), None)
            if i is None:
                raise ValidationError(f"{old} isn't there any more")
            if what == "boxes":
                item["pin"] = item.get("pin") or d[what][i]["pin"]
                callflow.renumber(d, "vm:" + str(old), "vm:" + item[key])
            else:
                callflow.renumber(d, str(old), item[key])
                callflow.renumber({what: [item]}, str(old), item[key])
            d[what][i] = item
        changed_pin = what == "boxes" and item.get("pin")
        new = self.change(edit)
        if what == "boxes" and old not in (None, item[key]):
            self.mail.moved(old, item[key])
        if changed_pin:
            self.mail.forget_pin(item[key])
            self.ast.run("voicemail reload")
        return next(x for x in new[what] if x[key] == item[key])

    def drop(self, what, which):
        key = self.KEY[what]

        def edit(d):
            d[what] = [x for x in d[what] if x[key] != str(which)]
        self.change(edit)
        if what == "boxes":
            self.mail.wipe(which)

    def save_greeting(self, gid, name, words="", audio=None):
        """A new one needs audio; without it only the name changes."""
        if audio is not None:
            pbxaudio.check_wav(audio)
        with self.lock:
            d = self.read()
            if gid and not any(g["id"] == str(gid) for g in d["greetings"]):
                raise ValidationError("that greeting isn't there")
            if not gid and audio is None:
                raise ValidationError("there is nothing to hear yet")
            new = str(gid or 1 + max((int(g["id"]) for g in d["greetings"]), default=0))
        if audio is not None:
            self.greetings.write(new, audio)

        def edit(d):
            g = next((g for g in d["greetings"] if g["id"] == new), None)
            if not g:
                g = {"id": new}
                d["greetings"].append(g)
            g.update(name=name, **({"text": words} if audio is not None else {}))
        self.change(edit)
        return new

    def drop_greeting(self, gid):
        def edit(d):
            used = next((m for m in d["menus"] if m["greeting"] == str(gid)), None)
            if used:
                raise ValidationError(f"menu {used['ext']} still plays it")
            d["greetings"] = [g for g in d["greetings"] if g["id"] != str(gid)]
        self.change(edit)
        self.greetings.remove(gid)

    def record(self, number):
        """Ring a phone; who picks up speaks after the beep and hears it back."""
        w = self.where(number)
        if w["to"] not in ("line", "router") or w.get("kind") not in (None, KINDS["phone"]):
            raise ValidationError(f"{number} isn't a phone that can be called")
        if self.recording()["busy"]:
            raise ValidationError("a recording is running already")
        try:
            os.remove(self.greetings.taken)
        except FileNotFoundError:
            pass
        self.ast.run(f"channel originate Local/{w['number']}@pbx-callme/n extension s@pbx-record")

    def recording(self):
        rows = [l.split("!") for l in self.ast.run("core show channels concise").splitlines()]
        on = [r for r in rows if len(r) > 5 and r[1] == "pbx-record"]
        ringing = any("@pbx-callme" in r[0] for r in rows)
        done = os.path.exists(self.greetings.taken) and os.path.getsize(self.greetings.taken) > 44 + 4800
        return {"busy": bool(on or ringing), "state": "recording" if any(r[5] == "Record" for r in on) else
                "playing it back" if on and done else "ringing" if ringing or on else "done" if done else "nothing recorded"}

    # ----- looking -----
    def status(self):
        """What Asterisk says right now, merged with the record (never a password)."""
        d = self.read()
        out = {"running": False, "error": None, "calls": [], "up": None}
        seen = {}
        try:
            up = re.search(r"System uptime: (\d+)", self.ast.run("core show uptime seconds"))
            seen = contacts(self.ast.run("pjsip show contacts"))
            names = {"trunk-" + t["id"]: t["name"] for t in d["trunks"]}
            out.update(running=True, up=int(up.group(1)) if up else None,
                       calls=[{**c, "who": names.get(c["who"], c["who"])}
                              for c in channels(self.ast.run("core show channels concise"))])
        except PbxError as e:
            out["error"] = str(e)
        out["lines"] = [{**{k: v for k, v in l.items() if k != "password"}, "seen": seen.get(l["ext"]),
                         **({"now": self.clock.status(l)} if l["kind"] == "clock" else {})} for l in d["lines"]]
        out["trunks"] = [{**t, "seen": seen.get("trunk-" + t["id"])} for t in d["trunks"]]
        out.update({k: d[k] for k in ("routes", "networks", "groups", "menus", "zone")})
        out["greetings"] = [{**g, "secs": self.greetings.secs(g["id"])} for g in d["greetings"]]
        out["boxes"] = []
        for b in d["boxes"]:
            m = self.mail.messages(b["box"])
            out["boxes"].append({"box": b["box"], "name": b["name"], "new": sum(x["new"] for x in m), "old": sum(not x["new"] for x in m)})
        out["speaks"] = self.speaker.available()
        out["voices"] = self.speaker.voices()
        out["airports"] = [{"code": k, **v} for k, v in sorted(self.clock.weather.known().items())]
        out["emergency"] = any(Pattern(r["pattern"] + "$").match("911") for r in d["routes"])
        return out

    def where(self, number, came_from="phones"):
        """Where a dialed number goes, asked of Asterisk itself."""
        number = re.sub(r"[\s().-]", "", str(number or ""))
        if not re.fullmatch(r"\+?[0-9*#]{1,20}", number):
            raise ValidationError("type a number to try")
        d = self.read()
        ctx = "pbx-phones" if came_from == "phones" else "trunk-" + str(came_from)
        if ctx != "pbx-phones" and came_from not in {t["id"] for t in d["trunks"]}:
            raise ValidationError("unknown router")
        said = self.ast.run(f"dialplan show {number}@{ctx}")
        m = re.search(r"^\s*'([^']+)' =>\s+1\. (\w+)\(([^\n]*?)\)\s+\[", said, re.M)
        if not m:
            return {"number": number, "to": None}
        line = next((l for l in d["lines"] if l["ext"] == m.group(1)), None)
        if line:
            return {"number": number, "to": "line", "name": line["name"], "kind": KINDS[line["kind"]]}
        for what, kind in (("groups", "ring group"), ("menus", "menu")):
            x = next((x for x in d[what] if x["ext"] == m.group(1)), None)
            if x:
                return {"number": number, "to": what[:-1], "name": x["name"], "kind": kind}
        r = next((r for r in d["routes"] if asterisk_pattern(r["pattern"]) == m.group(1)), None)
        if not r:
            return {"number": number, "to": None}
        return {"number": number, "to": "router", "pattern": r["pattern"], "sends": r["add"] + number[r["strip"]:],
                "name": next(t["name"] for t in d["trunks"] if t["id"] == r["to"])}


# ---------------- the router's half ----------------

def peer_for(node, number):
    """The dial peer a router would use for a number that arrives whole, or None."""
    fits = [q for q in node.peers if q["pattern"] and not q["shut"] and q["pattern"].match(number)]
    return min(fits, key=lambda q: (q["pattern"].rank(), q["pref"]), default=None)


def _ours(node, us):
    return [q for q in node.peers if q["target"] == f"ipv4:{us}" and q["desc"] == PEER_NOTE]


def reach(node, numbers, us):
    """{number: None when the router sends it here, else why not}"""
    out = {}
    for n in numbers:
        q = peer_for(node, n)
        out[n] = None if q and (q["target"] or "").split(":")[0:2] == ["ipv4", us] else \
            "the router doesn't know this number" if not q else \
            f"the router keeps it: dial peer {q['tag']}" + (f" ({q['desc']})" if q["desc"] else "")
    return out


def _runs(numbers):
    """['5900','5901','5910'] -> [('5900','5901'), ('5910','5910')]"""
    out = []
    for n in sorted(numbers, key=lambda x: (len(x), x)):
        if out and len(n) == len(out[-1][1]) and int(n) == int(out[-1][1]) + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def peer_commands(node, numbers, us):
    """What makes the router send these numbers here, and take calls from here.
    -> (commands, {number: why it can't})"""
    why = reach(node, numbers, us)
    missing = [n for n, w in why.items() if w and not peer_for(node, n)]
    cmds = [f"no dial-peer voice {q['tag']} voip" for q in _ours(node, us)
            if not any(q["pattern"] and q["pattern"].match(n) for n in numbers)]
    tags = {q["tag"] for q in node.peers} - {int(c.split()[3]) for c in cmds}
    pats = [p for a, b in _runs(missing) for p in range_to_patterns(a, b)]
    for p in pats:
        tag = next((t for t in PEER_TAGS if t not in tags), None)
        if tag is None:
            raise ValidationError("no free dial peer between 1600 and 1699 on the router")
        tags.add(tag)
        cmds += [f"dial-peer voice {tag} voip", f" description {PEER_NOTE}", f" destination-pattern {p}$",
                 " session protocol sipv2", f" session target ipv4:{us}", " dtmf-relay rtp-nte",
                 " codec g711ulaw", " no vad"]
    if node.guarded and not node.trust_all and us not in node.trusted:
        cmds += ["voice service voip", " ip address trusted list", f"  ipv4 {us}"]
    return cmds, {n: w for n, w in why.items() if w and n not in missing}
