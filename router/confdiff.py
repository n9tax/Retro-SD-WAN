"""Diff two IOS running-configs into the command list that transforms one
into the other. Powers the editable Raw Config page.

The config is parsed into an indentation-based hierarchy. For each block:
  - lines present only in the old config  ->  `no <line>`
  - lines present only in the new config  ->  `<line>`
  - sub-blocks are entered (header emitted) and diffed recursively.

Opaque blocks (banners, certificates) can't be diffed line-wise and are
reported as warnings instead of generating commands.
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


def _diff_children(old_children, new_children, depth, cmds, warnings, path):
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


def diff_configs(old_text, new_text):
    """Return (commands, warnings) transforming old -> new."""
    old = parse_tree(old_text)
    new = parse_tree(new_text)
    cmds, warnings = [], []
    _diff_children(old.children, new.children, 0, cmds, warnings, [])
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
