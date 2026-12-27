"""TCL IVR application management: scripts, audio prompts, apps, numbers.

An IVR service on IOS has three parts: a TCL script in flash, an
`application/service` definition (with params), and a dial peer that maps a
number to the service. We use outbound voip peers (`service X out-bound`,
`session target loopback:rtp`) so calls from local FXS/SIP phones work.
"""
import re

from .generate import ValidationError

IVR_TAG_BASE = 1500
IVR_TAG_MAX = 1549

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,30}$")


def parse_applications(raw):
    """Parse the `application` block from a running-config (indent-aware)."""
    apps = []
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].rstrip() == "application":
            i += 1
            current = None
            while i < len(lines):
                line = lines[i].rstrip("\r")
                if line.strip() == "!" :
                    i += 1
                    continue
                if not line.startswith(" "):
                    break  # end of application block
                s = line.strip()
                m = re.match(r"service (\S+)\s+(\S+)", s)
                if line.startswith(" ") and not line.startswith("  ") and m:
                    current = {"name": m.group(1), "script": m.group(2),
                               "params": {}, "paramspaces": {}}
                    apps.append(current)
                elif current is not None and line.startswith("  "):
                    pm = re.match(r"param (\S+)\s+(.*)$", s)
                    ps = re.match(r"paramspace (\S+)\s+(\S+)\s+(.*)$", s)
                    if pm:
                        current["params"][pm.group(1)] = pm.group(2).strip()
                    elif ps:
                        current["paramspaces"].setdefault(
                            ps.group(1), {})[ps.group(2)] = ps.group(3).strip()
                i += 1
        else:
            i += 1
    return apps


def files_of(app):
    """The flash paths a service needs: its script and the audio in its settings."""
    out = []
    for v in [app.get("script") or "", *(app.get("params") or {}).values()]:
        m = re.match(r"^flash0?:/*([\w./-]+\.(?:tcl|au|wav))$", str(v).strip())
        if m and m[1] not in out:
            out.append(m[1])
    return out


def generate_app_commands(app, delete=False):
    """app: {name, script, params?: {k: v}, english?: bool}"""
    name = app.get("name", "")
    if not NAME_RE.match(name):
        raise ValidationError(f"bad application name {name!r}")
    if delete:
        return ["application", f" no service {name}", "exit"]
    script = (app.get("script") or "").strip()
    if not re.match(r"^[\w./:-]+\.tcl$", script):
        raise ValidationError(f"script must be a .tcl path, got {script!r}")
    if not script.startswith(("flash:", "slot0:", "tftp:", "http:")):
        script = "flash:/" + script.lstrip("/")
    cmds = ["application", f" service {name} {script}"]
    for k, v in (app.get("params") or {}).items():
        if not re.match(r"^[\w-]+$", k) or not re.match(r"^[\w./: -]+$", str(v)):
            raise ValidationError(f"bad param {k}={v!r}")
        cmds.append(f"  param {k} {v}")
    if app.get("english"):
        cmds.append("  paramspace english location flash:/media/en/")
        cmds.append("  paramspace english index 1")
    cmds += [" exit", "exit"]
    return cmds


def generate_number_commands(parsed, number, service, delete=False):
    """Map a dialable number to an IVR service via an outbound voip peer."""
    number = str(number).strip()
    if not re.match(r"^[\d*#]{1,16}$", number):
        raise ValidationError(f"bad number {number!r}")
    peers = parsed.get("dial_peers", [])
    existing = next((p for p in peers
                     if IVR_TAG_BASE <= p["tag"] <= IVR_TAG_MAX
                     and p.get("destination_pattern") == number), None)
    if delete:
        if not existing:
            raise ValidationError(f"no IVR number {number} to remove")
        return [f"no dial-peer voice {existing['tag']}"]
    if not NAME_RE.match(service or ""):
        raise ValidationError(f"bad service name {service!r}")
    if existing:
        tag = existing["tag"]
    else:
        used = {p["tag"] for p in peers}
        tag = IVR_TAG_BASE
        while tag in used:
            tag += 1
        if tag > IVR_TAG_MAX:
            raise ValidationError("no free IVR dial-peer tags (1500-1549)")
    return [f"dial-peer voice {tag} voip",
            f" description IVR {service} (app-managed)",
            f" service {service} out-bound",
            f" destination-pattern {number}",
            " session target loopback:rtp",
            "exit"]


def ivr_peers(parsed):
    """IVR number assignments visible in the parsed config."""
    out = []
    for p in parsed.get("dial_peers", []):
        if IVR_TAG_BASE <= p["tag"] <= IVR_TAG_MAX and p.get("service"):
            out.append({"tag": p["tag"],
                        "number": p.get("destination_pattern"),
                        "service": p["service"].replace(" out-bound", "")})
    return out


def flash_path_for(relpath):
    """Local media-relative path -> flash path (en/ files live in media/en/)."""
    relpath = relpath.replace("\\", "/").lstrip("/")
    if relpath.startswith("en/"):
        return "media/en/" + relpath[3:]
    return relpath


def parse_flash_listing(text):
    """`dir /recursive flash:` (or dir flash:) -> {path: size}."""
    files = {}
    directory = ""
    for line in text.splitlines():
        m = re.match(r"^Directory of flash0?:?/?(.*)$", line.strip())
        if m:
            directory = m.group(1).strip("/")
            continue
        m = re.match(r"^\s*\d+\s+[-rwd]+\s+(\d+)\s+.*?\s(\S+)\s*$", line)
        if m and "d" not in line.split()[1]:
            name = m.group(2)
            path = (directory + "/" + name).lstrip("/") if directory else name
            files[path] = int(m.group(1))
    return files
