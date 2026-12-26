"""One local login on a router or switch, and no other local users.

Nothing that lets somebody in goes away before the new login is proven: change()
adds it, checks that the device stored this very password (RADIUS may answer the
test sign-in, the local user counts when RADIUS is down), signs in anew, lets the
app remember it, and only then deletes the rest and saves."""
import base64
import hashlib
import hmac
import re

from router.generate import ValidationError

_B64 = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_ITOA = b"./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _cisco64(raw):
    return base64.b64encode(raw).rstrip(b"=").translate(bytes.maketrans(_B64, _ITOA)).decode()


def _md5crypt(password, salt):
    pw, salt = password.encode(), salt.encode()
    md5 = lambda b: hashlib.md5(b).digest()                          # noqa: E731
    alt = md5(pw + salt + pw)
    d = pw + b"$1$" + salt + (alt * (len(pw) // 16 + 1))[:len(pw)]
    n = len(pw)
    while n:
        d += b"\0" if n & 1 else pw[:1]
        n >>= 1
    h = md5(d)
    for i in range(1000):
        h = md5((pw if i & 1 else h) + (salt if i % 3 else b"") + (pw if i % 7 else b"") + (h if i & 1 else pw))
    out = b""
    for a, b, c in ((0, 6, 12), (1, 7, 13), (2, 8, 14), (3, 9, 15), (4, 10, 5)):
        v = h[a] << 16 | h[b] << 8 | h[c]
        out += bytes(_ITOA[v >> s & 63] for s in (0, 6, 12, 18))
    return (out + bytes(_ITOA[h[11] >> s & 63] for s in (0, 6))).decode()


def is_password(kind, stored, password):
    """Does a stored secret (type 4, 5, 8 or 9) belong to this password?"""
    if kind == "4":
        want = _cisco64(hashlib.sha256(password.encode()).digest())
    else:
        m = re.fullmatch(r"\$(1|8|9)\$([^$]+)\$(\S+)", stored)
        if not m or (m.group(1), kind) not in (("1", "5"), ("8", "8"), ("9", "9")):
            return False
        salt, stored = m.group(2), m.group(3)
        want = _md5crypt(password, salt) if kind == "5" else _cisco64(
            hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 20000) if kind == "8" else
            hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=1, p=1, dklen=32))
    return hmac.compare_digest(want, stored)


def users(running):
    """{name: its lines}, in the order the device lists them"""
    out = {}
    for m in re.finditer(r"(?m)^username (\S+)[^\n]*", running.replace("\r", "")):
        out.setdefault(m.group(1), []).append(m.group(0).rstrip())
    return out


def _uses_local(running):
    """Would a local user get in over the network?"""
    text = running.replace("\r", "")
    if re.search(r"(?m)^aaa new-model", text):
        m = re.search(r"(?m)^aaa authentication login default (.+)$", text)
        return not m or "local" in m.group(1).split()
    vtys = re.findall(r"(?m)^line vty [^\n]*\n((?: [^\n]*\n?)*)", text)
    return bool(vtys) and all(re.search(r"(?m)^ login local", b) for b in vtys)


def check(user, password):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,31}", user or ""):
        raise ValidationError("a user name starts with a letter; then letters, digits, dots, dashes or underscores")
    if not re.fullmatch(r"[!-~]{8,25}", password or "") or "?" in password:
        raise ValidationError("the password needs 8 to 25 characters, no spaces and no question mark (the routers can't take more)")
    if password.lower() == user.lower():
        raise ValidationError("the password can't be the user name")


def look(running, user):
    """What change() would do. -> {"users", "remove", "problem", "note"}"""
    have = list(users(running))
    out = {"users": have, "remove": [u for u in have if u != user], "problem": None, "note": None}
    if not _uses_local(running):
        out["problem"] = "its sign-in doesn't use local users: move it to RADIUS first (RADIUS tab)"
    if re.search(r"(?m)^ +ppp authentication (?!.*\bradius\b)", running) and out["remove"]:
        out["note"] = "it also checks PPP links, maybe against these users"
    return out


def plan(running, user, password, enable):
    """-> {"first", "undo", "then"}: add the login, take that back, delete the rest."""
    old, first, undo = users(running), [], []
    if any(" password " in l for l in old.get(user, [])):
        first.append(f"no username {user}")                  # IOS won't have a password and a secret
    first.append(f"username {user} privilege 15 secret {password}")
    undo += old.get(user) or [f"no username {user}"]
    then = [f"no username {u}" for u in old if u != user]
    if enable:
        first.append(f"enable secret {password}")
        was = re.search(r"(?m)^enable secret [^\n\r]+", running)
        undo.append(was.group(0).rstrip() if was else "no enable secret")
        if re.search(r"(?m)^enable password ", running):
            then.append("no enable password")
    return {"first": first, "undo": undo, "then": then}


def stored(running, user, password, enable):
    """None when the device holds exactly this login, else what's wrong."""
    lines = " ".join(users(running).get(user, []))
    m = re.search(r" secret (\d) (\S+)", lines)
    if not m or not is_password(m.group(1), m.group(2), password):
        return f"the device didn't store the password for {user} as typed"
    if " privilege 15" not in lines:
        return f"{user} didn't get full rights (privilege 15)"
    if enable:
        m = re.search(r"(?m)^enable secret (\d) (\S+)", running.replace("\r", ""))
        if not m or not is_password(m.group(1), m.group(2), password):
            return "the device didn't store the enable secret as typed"
    return None


def _why(errors):
    from router import hide
    return "; ".join(f"{hide.command(e['command'])}: {hide.answer(e['command'], e['output']).strip() or 'refused'}" for e in errors)


def change(session, user, password, enable, sign_in, keep):
    """session: the open one. sign_in(): a new session with the new login, or
    raises. keep(): the app remembers the new login from here on.
    -> {"ok", "error", "undone", "removed", "left", "saved"}"""
    read = lambda s: s.run("show running-config", timeout=90)         # noqa: E731
    running = read(session)
    problem = look(running, user)["problem"]
    out = {"ok": False, "error": problem, "undone": True, "removed": [], "left": [], "saved": False}
    if problem:
        return out
    p, fresh = plan(running, user, password, enable), None
    try:
        _, errors = session.apply_config(p["first"])
        why = _why(errors) or stored(read(session), user, password, enable)
        if not why:
            fresh = sign_in()
    except Exception as e:
        why = f"a new sign-in failed: {e}"
    if why:
        try:
            _, errors = session.apply_config(p["undo"])
        except Exception as e:
            errors = [{"command": "", "output": str(e)}]
        return {**out, "error": why, "undone": not errors}
    try:
        keep()
        before = users(running)
        _, errors = fresh.apply_config(p["then"]) if p["then"] else ([], [])
        now = read(fresh)
        out["left"] = [u for u in users(now) if u != user]
        out["removed"] = [u for u in before if u != user and u not in out["left"]]
        out["error"] = _why(errors) or (f"still there: {', '.join(out['left'])}" if out["left"] else None) or \
            stored(now, user, password, enable)
        out["saved"] = bool(fresh.save_config())
        if not out["saved"]:
            out["error"] = (out["error"] + "; " if out["error"] else "") + "the device didn't save its configuration"
        out["ok"] = not out["error"]
    except Exception as e:                                       # the new login works and is kept
        out["error"] = f"the new login is in, but the rest didn't finish: {e}"
    finally:
        fresh.disconnect()
    out["undone"] = False
    return out
