"""Moving a device's sign-in to RADIUS: the commands, and going back when it doesn't work."""
import socket
import sys
import threading
sys.path.insert(0, __file__.rsplit("/", 2)[0])
from router import aaa
from router.generate import ValidationError
from router.session import RouterSession

OLD = """hostname GW
enable secret 5 xyz
interface Loopback0
 ip address 192.0.2.1 255.255.255.255
!
interface GigabitEthernet0/1.20
 description to the switch
 ip address 192.0.2.130 255.255.255.252
!
line con 0
line aux 0
line vty 0 4
 password abc
 login
 transport input telnet
"""
V = "Cisco IOS Software, 3800 Software, Version {}, RELEASE SOFTWARE"
ARGS = ("198.51.100.5", "s3cret-key", "app", "app-pw")

p = aaa.plan(V.format("15.1(3)T2"), OLD, "192.0.2.1", *ARGS)
c = p["commands"]
assert p["interface"] == "Loopback0" and "ip radius source-interface Loopback0" in c
assert c[0] == "username app privilege 15 secret app-pw", "the way in comes before AAA"
assert "radius-server host 198.51.100.5 auth-port 1812 acct-port 1813 key s3cret-key" in c and "radius-server timeout 3" in c
assert c[1] == "aaa new-model" and "aaa authentication login default group radius local" in c
assert "aaa authentication login CONSOLE none" in c, "an open console stays open"
assert p["undo"][:2] == ["aaa authentication login default line", "no aaa authorization exec default"]

NEW = OLD.replace("line con 0\n", "line con 0\n login local\n").replace(" password abc\n login\n", " login local\n") + "username app privilege 15 secret 5 x\n"
p = aaa.plan(V.format("15.7(3)M"), NEW, "192.0.2.130", *ARGS)
assert p["interface"] == "GigabitEthernet0/1.20" and not any(x.startswith("username") for x in p["commands"])
assert p["commands"][1:3] == ["radius server RETRO-SDWAN", "address ipv4 198.51.100.5 auth-port 1812 acct-port 1813"]
assert "aaa authentication login CONSOLE local" in p["commands"] and p["undo"][0] == "aaa authentication login default local"

shut = NEW + "line vty 5 15\n login\n"
assert "line vty 5 15" not in aaa.plan(V.format("15.0(1)M4"), shut, "192.0.2.130", *ARGS)["commands"], "a telnet router stays one"
c = aaa.plan(V.format("15.0(1)M4"), shut.replace("transport input telnet", "transport input ssh"), "192.0.2.130", *ARGS)["commands"]
assert c[c.index("line vty 5 15") + 1] == "transport input ssh" and c.count("transport input ssh") == 1, "lines nobody could use don't open to telnet"

HAS = "aaa new-model\naaa authentication login default local\naaa authorization exec default local \n" + NEW.replace(" login local\n", "")
p = aaa.plan(V.format("16.06.06"), HAS, "192.0.2.1", *ARGS)
assert "aaa new-model" not in p["commands"] and "aaa authentication login CONSOLE local" in p["commands"], p
assert p["undo"][:2] == ["aaa authentication login default local", "aaa authorization exec default local"]
own = aaa.plan(V.format("16.06.06"), HAS.replace("line con 0\n", "line con 0\n login authentication MINE\n"), "192.0.2.1", *ARGS)
assert not any("CONSOLE" in x or x == "line con 0" for x in own["commands"]), "a console with its own list is left alone"

for bad in (("198.51.100.5", "k", "", "pw"), ("198.51.100.5", "k", "app", "a b"), ("198.51.100.5", "k", "app", "what?")):
    try:
        aaa.plan(V.format("15.1"), OLD, "192.0.2.1", *bad)
        raise AssertionError(bad)
    except ValidationError:
        pass
for host, v in (("192.0.2.9", V.format("15.1")), ("192.0.2.1", "nothing")):
    try:
        aaa.plan(v, OLD, host, *ARGS)
        raise AssertionError(host)
    except ValidationError:
        pass
print("commands OK")


class Session:
    def __init__(self, refuse=()):
        self.sent, self.refuse = [], refuse

    def apply_config(self, lines):
        self.sent += lines
        return [], [{"command": l, "output": "key s3c\b\b$ret-key\r\n   ^\n% Invalid input"} for l in lines if any(r in l for r in self.refuse)]


s = Session()
assert aaa.apply(s, p, lambda: None) == {"ok": True, "error": None, "undone": False} and s.sent == p["commands"]
s = Session()
r = aaa.apply(s, p, lambda: "a new sign-in failed")
assert not r["ok"] and r["undone"] and s.sent == p["commands"] + p["undo"]
tried = []
r = aaa.apply(Session(["radius server RETRO"]), p, lambda: tried.append(1))
assert not r["ok"] and r["undone"] and not tried and r["error"].endswith("RETRO-SDWAN: % Invalid input")
r = aaa.apply(Session(["login default"]), p, lambda: None)
assert not r["ok"] and not r["undone"], "say so when going back failed"
print("going back OK")

# signing in to a router whose AAA asks for the line password: every Enter counts as a try
got = []
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)


def router():
    c, _ = srv.accept()
    c.sendall(b"\r\nUser Access Verification\r\n\r\nPassword: ")
    buf, state = b"", "login"
    while True:
        d = c.recv(1000)
        if not d:
            return
        buf += d
        while b"\r" in buf:
            line, buf = buf.split(b"\r", 1)
            line = line.replace(b"\x15", b"").decode()
            got.append(line)
            if state == "login" and line == "vty-pw":
                state = ">"
                c.sendall(b"\r\nGW>")
            elif state == "login":
                c.sendall(b"\r\n% Authentication failed\r\n\r\nPassword: ")
            elif state == ">" and line == "enable":
                state = "enable"
                c.sendall(b"enable\r\nPassword: ")
            elif state == "enable":
                state = "#" if line == "en-pw" else ">"
                c.sendall(b"\r\nGW" + state.encode())
            else:
                c.sendall(line.encode() + b"\r\nGW" + state.encode())


threading.Thread(target=router, daemon=True).start()
s = RouterSession(lambda: {"transport": "telnet", "telnet": {"host": "127.0.0.1", "port": srv.getsockname()[1]},
                           "login_username": "app", "login_password": "vty-pw", "enable_password": "en-pw"})
s.connect()
assert got == ["vty-pw", "enable", "en-pw", "terminal length 0"], got
s.disconnect()
print("ALL PASS")
