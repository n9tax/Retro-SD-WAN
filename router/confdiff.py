"""Diff two IOS running-configs into the command list that transforms one
into the other. Powers the editable Raw Config page.

The config is parsed into an indentation-based hierarchy. For each block:
  - lines present only in the old config  ->  `no <line>`
  - lines present only in the new config  ->  `<line>`
  - sub-blocks are entered (header emitted) and diffed recursively.

Opaque blocks (banners, certificates) can't be diffed line-wise and are
reported as warnings instead of generating commands.

VLANs are compared by number, not by line: IOS regroups `vlan 10-11,20` whenever one
is added, and taking that for an edit once deleted the VLAN the app was talking over.
A trunk's allowed list only ever gets what was added or taken off, and a setting that
is replaced isn't removed first. What does get deleted goes last.
"""
import re
from collections import Counter

from .generate import ValidationError

# never try to line-diff these; their bodies aren't config commands
OPAQUE_RE = re.compile(r"^(banner\s|crypto pki certificate|menu\s)")

# noise that isn't part of the configuration proper
SKIP_RE = re.compile(
    r"^(!|Building configuration|Current configuration|end$|version\s"
    r"|boot-start-marker|boot-end-marker)")


class Node:
    __slots__ = ("line", "children", "indent")

    def __init__(self, line, indent):
        self.line = line
        self.indent = indent
        self.children = []

    def signature(self):
        """Content signature including all descendants."""
        return (self.line, tuple(c.signature() for c in self.children))


def parse_tree(text):
    root = Node("", -1)
    stack = [root]
    opaque = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if opaque is not None:
            # swallow everything more-indented or until the block clearly ends
            if indent > opaque.indent or stripped in ("^C",) \
                    or opaque.line.startswith("banner") and "^C" in stripped:
                opaque.children.append(Node(stripped, indent))
                if opaque.line.startswith("banner") and stripped.endswith("^C") \
                        and not stripped.startswith("banner"):
                    opaque = None
                continue
            opaque = None
        if SKIP_RE.match(stripped):
            continue
        while stack and indent <= stack[-1].indent:
            stack.pop()
        node = Node(stripped, indent)
        (stack[-1] if stack else root).children.append(node)
        stack.append(node)
        if OPAQUE_RE.match(stripped):
            opaque = node
    return root


VLAN_RE = re.compile(r"^vlan (\d[\d,\- ]*)$")
ALLOWED = "switchport trunk allowed vlan"
# one value each: the new line replaces the old one by itself
SINGLE_RE = re.compile(
    r"^(description|name|hostname|ip address|ip default-gateway|ip domain[ -]name|encapsulation|speed|duplex|mtu"
    r"|bandwidth|spanning-tree mode|switchport (?:mode|access vlan|voice vlan|trunk native vlan|trunk encapsulation))\s")


def _ids(text):
    """'10-11,20' -> {10, 11, 20}"""
    out = set()
    for part in text.replace(" ", "").split(","):
        a, _, b = part.partition("-")
        if not a.isdigit() or (b and not b.isdigit()) or not 1 <= int(a) <= int(b or a) <= 4094:
            raise ValidationError(f"{text!r} isn't a list of VLANs, like 1,10,20-22")
        out.update(range(int(a), int(b or a) + 1))
    return out


def _lists(ids, size=15):
    """{10, 11, 20} -> ['10-11,20'], several when there are many: IOS lines have a limit."""
    runs = []
    for i in sorted(ids):
        if runs and runs[-1][1] == i - 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    parts = [str(a) if a == b else f"{a}-{b}" for a, b in runs]
    return [",".join(parts[i:i + size]) for i in range(0, len(parts), size)]


def allowed(lines):
    """The VLANs a trunk with these lines carries. None: no list, so all of them."""
    now = None
    for line in lines:
        if not line.startswith(ALLOWED):
            continue
        what = line[len(ALLOWED):].split()
        word, rest = (what[0], "".join(what[1:])) if what and not what[0][0].isdigit() else ("", "".join(what))
        full = set(range(1, 4095)) if now is None else now
        if word in ("all", "none"):
            now = None if word == "all" else set()
        elif word == "except":
            now = set(range(1, 4095)) - _ids(rest)
        elif word in ("", "add", "remove"):
            now = _ids(rest) if not word else full | _ids(rest) if word == "add" else full - _ids(rest)
        else:
            raise ValidationError(f"can't read {line!r}")
    return None if now is not None and len(now) == 4094 else now


def _diff_allowed(old, new, pad):
    a, b = allowed(c.line for c in old), allowed(c.line for c in new)
    if a == b:
        return []
    if b is None:
        return [f"{pad}no {ALLOWED}"]
    if not b:
        return [f"{pad}{ALLOWED} none"]
    if a is None:
        first, *more = _lists(b)
        return [f"{pad}{ALLOWED} {first}"] + [f"{pad}{ALLOWED} add {x}" for x in more]
    return [f"{pad}{ALLOWED} add {x}" for x in _lists(b - a)] + [f"{pad}{ALLOWED} remove {x}" for x in _lists(a - b)]


def _vlans(root):
    """Takes the `vlan` blocks out of the tree -> {number: [lines inside]}"""
    out, rest = {}, []
    for c in root.children:
        m = VLAN_RE.match(c.line)
        if not m:
            rest.append(c)
            continue
        for i in _ids(m[1]):
            out.setdefault(i, []).extend(x for x in c.children if x.line not in [y.line for y in out.get(i, [])])
    root.children = rest
    return out


def _diff_vlans(old, new, warnings):
    """-> (commands to make or change VLANs, commands to delete some)"""
    make, plain = [], {i for i in new if i not in old and not new[i]}
    for x in _lists(plain):
        make += [f"vlan {x}", "exit"]
    for i in sorted(set(new) - plain):
        inside = []
        _diff_children(old.get(i, []), new[i], 1, inside, warnings, [f"vlan {i}"])
        if inside or i not in old:
            make += [f"vlan {i}", *inside, "exit"]
    return make, [f"no vlan {x}" for x in _lists(set(old) - set(new))]


def _setting(line):
    m = SINGLE_RE.match(line)
    return m[1] if m and not line.endswith(" secondary") else None


def _diff_children(old_children, new_children, depth, cmds, warnings, path):
    lists = []
    if depth:
        lists = _diff_allowed(old_children, new_children, " " * depth)
        old_children = [c for c in old_children if not c.line.startswith(ALLOWED)]
        new_children = [c for c in new_children if not c.line.startswith(ALLOWED)]
    old_by_line = {}
    for c in old_children:
        old_by_line.setdefault(c.line, []).append(c)
    new_by_line = {}
    for c in new_children:
        new_by_line.setdefault(c.line, []).append(c)

    old_sigs = Counter(c.signature() for c in old_children)
    new_sigs = Counter(c.signature() for c in new_children)

    pad = " " * depth

    # removals: in old, not in new (by full signature); if a block with the
    # same header exists in new, recurse instead of removing wholesale
    for c in old_children:
        sig = c.signature()
        if new_sigs.get(sig):
            new_sigs[sig] -= 1
            continue
        if OPAQUE_RE.match(c.line):
            if c.line not in new_by_line:
                warnings.append(f"{c.line!r}: opaque block removed — apply "
                                "manually via the console")
            continue
        if c.line in new_by_line:
            continue  # header survives; child-level diff handles the rest
        if _setting(c.line) and any(_setting(n.line) == _setting(c.line) for n in new_children):
            continue  # its new value replaces it
        if c.line.startswith("no "):
            if not any(n.line.startswith(c.line[3:]) for n in new_children):
                cmds.append(pad + c.line[3:])
            continue
        cmds.append(f"{pad}no {c.line}")

    # walk new config in order: additions and recursions
    old_sigs2 = Counter(c.signature() for c in old_children)
    for c in new_children:
        sig = c.signature()
        if old_sigs2.get(sig):
            old_sigs2[sig] -= 1
            continue  # identical block already present
        if OPAQUE_RE.match(c.line):
            warnings.append(f"{c.line!r}: opaque block changed/added — apply "
                            "manually via the console")
            continue
        olds = old_by_line.get(c.line)
        if olds:
            # same header, different innards -> enter and recurse
            before = len(cmds)
            cmds.append(f"{pad}{c.line}")
            _diff_children(olds[0].children, c.children, depth + 1,
                           cmds, warnings, path + [c.line])
            if len(cmds) == before + 1:
                cmds.pop()   # nothing actually changed inside
            else:
                cmds.append(f"{pad}exit" if depth == 0 else f"{pad}exit")
        else:
            # brand new line/block: emit it and all its children
            def emit(node, d):
                cmds.append(" " * d + node.line)
                for ch in node.children:
                    emit(ch, d + 1)
            emit(c, depth)
            if c.children:
                cmds.append(f"{pad}exit")
    cmds += lists


def diff_configs(old_text, new_text):
    """Return (commands, warnings) transforming old -> new."""
    old = parse_tree(old_text)
    new = parse_tree(new_text)
    warnings = []
    cmds, deleted = _diff_vlans(_vlans(old), _vlans(new), warnings)
    _diff_children(old.children, new.children, 0, cmds, warnings, [])
    cmds += deleted
    dangerous = [c for c in cmds if re.match(
        r"^no (interface (Gigabit|Fast|Serial|Async|Loopback)"
        r"|line |username |enable secret|ip route 0\.0\.0\.0)", c.strip())]
    for d in dangerous:
        warnings.append(f"heads up: {d.strip()!r} — double-check this one")
    if len(cmds) > 400:
        raise ValidationError(
            f"diff produced {len(cmds)} commands — that's a rewrite, not an "
            "edit. Apply big changes in smaller pieces.")
    return cmds, warnings


def same(a, b):
    """Do two configs say the same, however their VLANs are grouped?"""
    try:
        return diff_configs(a, b) == ([], []) == diff_configs(b, a)
    except ValidationError:
        return False


# ---------------- what an edit would break ----------------

def _interfaces(text):
    return {c.line.split(None, 1)[1]: [x.line for x in c.children] for c in parse_tree(text).children if c.line.startswith("interface ")}


def ports_in(text, ids):
    """Access ports that are in these VLANs and not shut -> {port: VLAN}"""
    out = {}
    for name, lines in _interfaces(text).items():
        vid = next((int(x.split()[-1]) for x in lines if re.match(r"switchport access vlan \d+$", x)), None)
        if vid in ids and "shutdown" not in lines and "switchport mode trunk" not in lines:
            out[name] = vid
    return out


def cutoff(text, cmds, address):
    """Commands that may cut the app off from the device, or leave ports dead -> [why]
    text: its config now. address: the one the app connects to."""
    ports, why, port = _interfaces(text), [], None
    ours = next((n for n, lines in ports.items() if any(x.split()[:3] == ["ip", "address", address] for x in lines)), None)
    vid = int(ours[4:]) if ours and re.fullmatch(r"Vlan\d+", ours) else None
    carries = lambda lines: (now := allowed(lines)) is None or vid in now      # noqa: E731
    trunk = lambda n: "switchport mode trunk" in ports.get(n, []) and "shutdown" not in ports[n]      # noqa: E731
    for raw in cmds:
        c = raw.strip()
        if not raw.startswith(" "):
            m = re.match(r"(no )?interface (.+)", c)
            port = m[2] if m and not m[1] else None
            if m and m[1] and m[2] == ours:
                why.append(f"{c}: the app reaches this device through {ours}")
            if m := re.match(r"no vlan (\d[\d,-]*)$", c):
                gone = _ids(m[1])
                if vid in gone:
                    why.append(f"{c}: the app reaches this device through VLAN {vid}")
                if dead := ports_in(text, gone):
                    why.append(f"{c}: {', '.join(dead)} would go dead, still in {'that VLAN' if len(gone) == 1 else 'those VLANs'}")
            elif re.match(r"no (ip route 0\.0\.0\.0 |ip default-gateway)|(no )?aaa (new-model|authentication login default)|no ip ssh", c):
                why.append(f"{c}: may stop the app from reaching this device or signing in")
            continue
        if not port:
            continue
        if port == ours and re.match(r"shutdown|(no )?ip (address|access-group)|(no )?vrf forwarding", c):
            why.append(f"{port}: {c}: the app reaches this device through this interface")
        elif trunk(port):
            if re.match(r"shutdown|(no )?switchport (mode|access)|(no )?channel-group", c):
                why.append(f"{port}: {c}: this is a trunk in use")
            elif vid and c.startswith(ALLOWED):
                had = carries(ports[port])
                ports[port].append(c)
                if had and not carries(ports[port]):
                    why.append(f"{port}: {c}: takes VLAN {vid} off this trunk, and the app may come in through it")
    return why
