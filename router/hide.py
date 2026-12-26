"""Keeps passwords out of what the pages show. Commands and router answers come
back to the browser so people can see what was sent; the secrets in them don't."""
import re

STARS = "***"
_WORDS = [re.compile(p, re.I) for p in (
    r"((?:^|\s)(?:password|secret)(?: \d)? )(?!(?:\d )?\*\*\*)(\S.*?)(?= realm |$)",
    r"((?:^|^radius-server .*|^tacacs-server .*|^crypto isakmp )key(?: \d)? )(?!generate\b|chain\b|(?:\d )?\*\*\*)(\S+)",
    r"(^snmp-server community )(?!\*\*\*)(\S+)",
    r"(_secret )(?!\*\*\*)(\S+)")]


def command(line):
    """'username x secret abc' -> 'username x secret ***'"""
    if re.match(r"\s*(no )?(description|banner|name)\b", line, re.I):
        return line
    lead = line[:len(line) - len(line.lstrip())]
    text = line[len(lead):]
    for w in _WORDS:
        text = w.sub(lambda m: m.group(1) + STARS, text)
    return lead + text


def answer(line, output):
    """What the router said to a command. A long one is echoed in pieces, secret
    and all, so for those only the complaint itself is kept."""
    if command(line) == line:
        return output
    secrets = [m.group(2) for w in _WORDS for m in w.finditer(line.strip())]
    said = "\n".join(l.strip() for l in str(output).splitlines() if l.strip().startswith("%"))
    for s in secrets:
        said = said.replace(s, STARS)
    return said


def response(x):
    """The same for everything in an answer to the browser."""
    if isinstance(x, list):
        return [response(v) for v in x]
    if not isinstance(x, dict):
        return x
    out = {k: [command(c) if isinstance(c, str) else response(c) for c in v]
           if k.endswith("commands") and isinstance(v, list) else response(v) for k, v in x.items()}
    if isinstance(x.get("command"), str):
        out["command"] = command(x["command"])
        if isinstance(x.get("output"), str):
            out["output"] = answer(x["command"], x["output"])
    return out
