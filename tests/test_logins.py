"""One login everywhere: nobody gets locked out, and no password reaches a page."""
import subprocess
import sys
sys.path.insert(0, __file__.rsplit("/", 2)[0])
from router import hide, logins
from router.generate import ValidationError

# ---- the stored secret is this password (published examples, and openssl's md5crypt)
for kind, h in (("4", "2btjjy78REtmYkkW0csHUbJZOstRXoWdX1mGrmmfeHI"),
                ("8", "$8$TnGX/fE4KGHOVU$pEhnEvxrvaynpi8j4f.EMHr6M.FzU8xnZnBr/tJdFWk"),
                ("9", "$9$2MJBozw/9R3UsU$2lFhcKvpghcyw8deP25GOfyZaagyUOGBymkryvOdfo6")):
    assert logins.is_password(kind, h, "hashcat"), kind
    assert not logins.is_password(kind, h, "hashcaT") and not logins.is_password("5", h, "hashcat")
for pw in ("a", "new-Pass.99", "exactly-16-chars", "seventeen-chars-x", "twenty-five-characters-ok"):
    h = subprocess.run(["openssl", "passwd", "-1", "-salt", "mERr", pw], capture_output=True, text=True).stdout.strip()
    assert logins.is_password("5", h, pw) and not logins.is_password("5", h, pw + "x"), pw
print("hashes OK")

AAA = "aaa new-model\naaa authentication login default group radius local\n"
RUN = "hostname GW\nenable secret 5 $1$old$enable\nenable password weak\n" + AAA + \
      "username cisco privilege 15 secret 5 $1$old$cisco\nusername tech password 7 0123\nline vty 0 4\n transport input ssh\n"


class Box:
    """A router that keeps users the way IOS does."""
    def __init__(self, text, refuse=(), truncate=False):
        self.lines, self.refuse, self.truncate, self.sent, self.saved, self.closed = \
            text.splitlines(), refuse, truncate, [], 0, 0

    def run(self, cmd, timeout=0):
        return "\r\n".join(self.lines) + "\r\n"

    def apply_config(self, cmds):
        bad = []
        for c in cmds:
            self.sent.append(c)
            if any(r in c for r in self.refuse):
                bad.append({"command": c, "output": c + "\r\n% Invalid input"})
                continue
            w = c.split()
            key = " ".join(w[1:3] if w[0] == "no" else w[:2]) + " "
            if w[0] == "no" or w[0] in ("username", "enable"):
                self.lines = [l for l in self.lines if not (l + " ").startswith(key)]
            if w[0] in ("username", "enable"):
                if w[-2] == "secret":
                    pw = w[-1][:-1] if self.truncate else w[-1]
                    h = subprocess.run(["openssl", "passwd", "-1", pw], capture_output=True, text=True).stdout.strip()
                    c = " ".join(w[:-1] + ["5", h])
                self.lines.append(c)
        return [], bad

    def save_config(self):
        self.saved += 1
        return True

    def disconnect(self):
        self.closed += 1


def go(box, user="admin", enable=True, sign_in=None, order=None):
    order = order if order is not None else []
    return logins.change(box, user, "new-Pass.99", enable, sign_in or (lambda: order.append("in") or box),
                         lambda: order.append(("keep", [u for u in logins.users(box.run(""))])))


order, b = [], Box(RUN)
r = go(b, order=order)
assert r == {"ok": True, "error": None, "undone": False, "removed": ["cisco", "tech"], "left": [], "saved": True}, r
assert order == ["in", ("keep", ["cisco", "tech", "admin"])], "the old users stay until the new one is proven and kept"
assert list(logins.users(b.run(""))) == ["admin"] and "enable password weak" not in b.lines and b.saved == b.closed == 1
b = Box(RUN)
assert go(b, user="cisco")["removed"] == ["tech"] and list(logins.users(b.run(""))) == ["cisco"]
b = Box(RUN)
assert go(b, user="tech")["ok"] and b.sent[0] == "no username tech", "a password has to go before a secret"
b = Box(RUN)
assert go(b, enable=False)["ok"] and "enable secret 5 $1$old$enable" in b.lines and "enable password weak" in b.lines


# ---- anything wrong before it is proven: back to exactly what it was
def broken():
    raise RuntimeError("connect failed")


for box, why, si in ((Box(RUN), "a new sign-in failed: connect failed", broken),
                     (Box(RUN, truncate=True), "didn't store the password", None),
                     (Box(RUN, refuse=["enable secret new"]), "enable secret ***: % Invalid input", None)):
    order = []
    r = go(box, sign_in=si, order=order)
    assert not r["ok"] and r["undone"] and why in r["error"] and "new-Pass" not in r["error"], r
    assert sorted(box.lines) == sorted(RUN.splitlines()) and not box.saved and ("keep" not in str(order)), box.lines
r = go(Box(RUN, refuse=["no username cisco"]))
assert not r["ok"] and r["left"] == ["cisco"] and r["removed"] == ["tech"] and r["saved"], r

# ---- devices where a local user wouldn't get in are left alone
for text in (RUN.replace("radius local", "radius"), "username x secret 5 y\nline vty 0 4\n password a\n login\n"):
    b = Box(text)
    r = go(b)
    assert "move it to RADIUS first" in r["error"] and not b.sent, r
assert logins.look("username x secret 5 y\nline vty 0 4\n login local\n", "admin")["problem"] is None
assert logins.look(RUN + "interface Serial0\n ppp authentication chap\n", "admin")["note"]
for u, p in (("", "long-enough"), ("1x", "long-enough"), ("a b", "long-enough"), ("admin", "short"), ("admin", "what-is-it?"),
             ("admin", "with a space"), ("admin", "x" * 26), ("administrator", "Administrator")):
    try:
        logins.check(u, p)
        raise SystemExit(f"{u}/{p} was accepted")
    except ValidationError:
        pass
print("changing OK")

# ---- what pages may show
for line, want in {"username admin privilege 15 secret pw1": "username admin privilege 15 secret ***",
                   " password 7 0123": " password 7 ***", "enable secret two words": "enable secret ***",
                   "credentials username 32 password abc realm lab": "credentials username 32 password *** realm lab",
                   "radius-server host 192.0.2.1 auth-port 1812 key abc": "radius-server host 192.0.2.1 auth-port 1812 key ***",
                   "key abc": "key ***", "snmp-server community pub RO": "snmp-server community *** RO",
                   "set authentication primary_secret abc": "set authentication primary_secret ***"}.items():
    assert hide.command(line) == want == hide.command(want), hide.command(line)
for line in ("service password-encryption", "no enable password", "crypto key generate rsa general-keys modulus 2048",
             "description the secret door", "security passwords min-length 8", "dial-peer voice 1 pots"):
    assert hide.command(line) == line, line
got = hide.response({"commands": ["enable secret pw1"], "n": 1, "routers": [{"commands": ["enable secret pw1"]}],
                     "errors": [{"command": "enable secret pw1", "output": "$cret pw1\n% Bad pw1 here"}],
                     "results": [{"command": "show clock", "output": "12:00"}]})
assert "pw1" not in str(got) and got["errors"][0]["output"] == "% Bad *** here" and got["results"][0]["output"] == "12:00", got
print("ALL PASS")
