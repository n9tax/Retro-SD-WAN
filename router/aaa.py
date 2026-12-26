"""Moves a Cisco router's or switch's sign-in to the RADIUS server (AAA), without
locking anybody out: a local user stays as the way in when the server is down, the
console keeps working as it did, and apply() proves a fresh sign-in through RADIUS
or puts the old way back."""
import re

from router.generate import ValidationError

SERVER = "RETRO-SDWAN"
CONSOLE = "CONSOLE"


def _block(running, header):
    """The indented lines under the first line starting with header."""
    m = re.search(rf"(?m)^{re.escape(header)}[^\n]*\n((?: [^\n]*\n?)*)", running.replace("\r", ""))
    return [l.strip() for l in m.group(1).splitlines()] if m else []


def _login(lines, console=False):
    """How a line asks for a sign-in now, as an AAA method."""
    for l in lines:
        if l.startswith("login local"):
            return "local"
        if l.startswith("login authentication"):
            return None                                  # has a list of its own: leave it
        if l == "login":
            return "line"
    return "none" if console else "line"                # a vty's default is "login"


def _interface(running, host):
    for m in re.finditer(r"(?m)^interface (\S+)[^\n]*\n((?: [^\n]*\n?)*)", running.replace("\r", "")):
        if re.search(rf"(?m)^ ip address {re.escape(host)} ", m.group(2)):
            return m.group(1)
    return None


def plan(version, running, host, server, secret, user, password):
    """-> {"commands": [..], "undo": [..], "interface"}. host: the address the app
    reaches the device at, which its RADIUS questions then come from too."""
    if not user or not password:
        raise ValidationError("the app needs a user name and password for this device first (Devices tab)")
    if not re.fullmatch(r"[!-~]+", password) or "?" in password:
        raise ValidationError("the device's password has a character IOS can't take in a command")
    iface = _interface(running, host)
    if not iface:
        raise ValidationError(f"no interface of this device has the address {host}")
    m = re.search(r"Version (\d+)\.(\d+)", version)
    if not m:
        raise ValidationError("can't tell which IOS version this is")
    new_style = (int(m.group(1)), int(m.group(2))) >= (15, 2)
    has_aaa = bool(re.search(r"(?m)^aaa new-model", running))
    old = {k: (re.search(rf"(?m)^{k} (.+?)\s*$", running) or [None, None])[1]
           for k in ("aaa authentication login default", "aaa authorization exec default")}
    cmds, undo = [], []
    if not re.search(rf"(?m)^username {re.escape(user)} ", running):
        cmds.append(f"username {user} privilege 15 secret {password}")
    if not has_aaa:                                      # until the next lines are in it asks the
        cmds.append("aaa new-model")                     # local users; some IOS has no radius-server before it
    if new_style:
        cmds += [f"radius server {SERVER}", f"address ipv4 {server} auth-port 1812 acct-port 1813",
                 "timeout 3", "retransmit 2", f"key {secret}", "exit"]
        gone = [f"no radius server {SERVER}"]
    else:
        cmds += [f"radius-server host {server} auth-port 1812 acct-port 1813 key {secret}",
                 "radius-server timeout 3", "radius-server retransmit 2"]
        gone = [f"no radius-server host {server} auth-port 1812 acct-port 1813", "no radius-server timeout", "no radius-server retransmit"]
    cmds.append(f"ip radius source-interface {iface}")
    gone.append(f"no ip radius source-interface {iface}")
    cmds.append("aaa authentication login default group radius local")
    con = None if has_aaa and _login(_block(running, "line con"), True) is None else _login(_block(running, "line con"), True)
    if has_aaa and con == "none" and old["aaa authentication login default"]:
        con = old["aaa authentication login default"]    # AAA already asked there, by the default list
    if con:
        cmds += [f"aaa authentication login {CONSOLE} {con}", "line con 0", f"login authentication {CONSOLE}", "exit"]
    cmds.append("aaa authorization exec default group radius local if-authenticated")
    # vty lines with "login" and no password let nobody in; AAA would open them to telnet
    vtys = re.findall(r"(?m)^line vty (\d+ \d+)[^\n]*\n((?: [^\n]*\n?)*)", running.replace("\r", ""))
    if not has_aaa and any(" transport input ssh" in b for _, b in vtys):
        for span, b in vtys:
            if "transport input" not in b and "password" not in b and "login local" not in b:
                cmds += [f"line vty {span}", "transport input ssh", "exit"]
    # "no aaa new-model" asks for a confirmation on newer IOS and forgets how the lines were
    # set, so going back means the same behaviour as before, still in AAA's words
    was = old["aaa authentication login default"] or _login(_block(running, "line vty")) or "local"
    undo.append(f"aaa authentication login default {was}")
    undo.append(f"aaa authorization exec default {old['aaa authorization exec default']}"
                if old["aaa authorization exec default"] else "no aaa authorization exec default")
    return {"commands": cmds, "undo": undo + gone, "interface": iface}


def _said(output):
    """Just the error: a long command is echoed in pieces, secret and all."""
    return " ".join(l.strip() for l in output.splitlines() if l.strip().startswith("%")) or "refused"


def apply(session, plan, sign_in):
    """session: the open one, kept until the end. sign_in(): opens a new one and
    returns None when RADIUS let it in, else what went wrong.
    -> {"ok", "error", "undone"}"""
    _, errors = session.apply_config(plan["commands"])
    why = "; ".join(f"{e['command'].split(' key ')[0].split(' secret ')[0]}: {_said(e['output'])}" for e in errors) or sign_in()
    if not why:
        return {"ok": True, "error": None, "undone": False}
    _, errors = session.apply_config(plan["undo"])
    # "no ..." for something that never got in is refused; the sign-in lines are what counts
    stuck = [e["command"] for e in errors if e["command"].startswith("aaa ")]
    return {"ok": False, "error": why, "undone": not stuck}
