"""The whole app against the fake network (tests/fake_ios.py), through its
own HTTP API:

    .venv/bin/python tests/test_app.py

- every phone page still answers, and a dial plan, ring group and IVR
  number really land in the router's config and can be read back;
- sign-in: what's closed, what stays open for phones, the failure limit;
- passwords never reach the browser, and saving the masked form keeps them;
- the stored map: discovered once, kept, offline gear stays on it.
"""
import atexit
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                   # noqa: E402

PORT = 27001
fake = subprocess.Popen([sys.executable, os.path.join(sandbox.HERE, "fake_ios.py"), str(PORT),
                         "--down", "BARN-RT"], stdout=subprocess.PIPE, text=True)
atexit.register(fake.kill)           # also when something below fails
DEVS = json.loads(fake.stdout.readline())
VG = "bell-vg"
sandbox.config({"devices": DEVS, "backups": {"enabled": False},
                "sip_trunk": {"caller_id": "12195550100", "password": "trunk-secret",
                              "target": "dns:sip.example.net", "username": "u1"},
                "unifi": {"url": "", "username": "", "password": "unifi-secret"},
                "dial_plan": {"trunk_port": "0/3/0:23", "access_digit": "7",
                              "unknown_to_trunk": True, "exclusions": [],
                              "sip_trunk": {"password": "trunk-secret"}}})   # the old second copy
import app as A                                  # noqa: E402


def ok(r):
    j = r.get_json(silent=True)
    assert r.status_code == 200, (r.request.path, r.status_code, r.get_data(as_text=True)[:400])
    return j


def show(c, cmd, device=VG):
    return ok(c.post("/api/command", json={"command": cmd, "device": device}))


def test_phone_pages(c):
    """Every GET the phone tabs make."""
    q = f"?device={VG}"
    for path in ("state", "t1", "ethernet", "interfaces", "ospf", "dns", "routing", "routing/table",
                 "routing/metrics", "dialpeers", "dialplan", "siptrunk", "ringgroup", "voiceports",
                 "phones", "phones/status", "phones/directory", "phones/xmlurls", "phones/screenart",
                 "ivr", "security", "dsp", "cdr", "linkstate", "linkstate/events", "config/raw",
                 "traffic", "monitoring", "backups", "settings", "netmap", "capture/status"):
        ok(c.get(f"/api/{path}{q}"))
    for path in ("xml/menu.xml", "xml/dir.xml", "xml/extensions.xml", "xml/calls.xml", "xml/idle.xml",
                 "prov/spadir.xml"):
        r = c.get(f"/api/{path}{q}")
        assert r.status_code == 200 and b"CiscoIPPhone" in r.data, (path, r.status_code, r.data[:200])
    t1 = ok(c.get("/api/t1" + q))["controllers"]
    assert t1[0]["id"] == "0/3/0" and t1[0]["pri_group"]["timeslots"] == "18-24", t1
    ph = ok(c.get("/api/phones" + q))["phones"]
    assert {(p["protocol"], p["number"]) for p in ph} == {("sip", "3230"), ("sip", "3231"), ("sccp", "3240")}, ph
    st = ok(c.get("/api/phones/status" + q))
    ext = {x["number"]: x["state"] for x in st["extensions"]}
    assert ext["3200"] == "connected" and ext["3201"] == "idle", ext
    slot = [s for s in st["pri"]["slots"] if s["n"] == 18][0]
    assert slot["busy"] and slot["call"]["calling"] == "3200", slot
    calls = {(x["caller"], x["called"]) for x in st["recent"]}
    assert calls == {("3230", "3200"), ("3201", "5550100")}, st["recent"][:2]
    print("phone pages OK")


def test_phone_changes(c):
    """Changes made in the app arrive in the router's config."""
    plan = {"trunk_port": "0/3/0:23", "access_digit": "7", "unknown_to_trunk": True, "exclusions": []}
    r = ok(c.post("/api/dialplan", json={"device": VG, "plan": plan}))
    assert r["ok"] and not r["errors"], r["errors"]
    peers = {p["tag"]: p for p in ok(c.get(f"/api/dialplan?device={VG}"))["managed_peers"]}
    assert peers[900]["pattern"] == "7T", peers
    # applying the same plan again rebuilds it, it doesn't pile up
    ok(c.post("/api/dialplan", json={"device": VG, "plan": plan}))
    again = {p["tag"]: p for p in ok(c.get(f"/api/dialplan?device={VG}"))["managed_peers"]}
    assert again == peers, again
    r = ok(c.post("/api/ringgroup", json={"device": VG, "members": ["3200", "3230"]}))
    assert r["ok"], r["errors"]
    assert ok(c.get(f"/api/ringgroup?device={VG}"))["members"] == ["3200", "3230"]
    ivr = ok(c.get(f"/api/ivr?device={VG}"))
    assert ivr["apps"][0]["name"] == "operator" and ivr["flash_free"] == 102400000, ivr["apps"]
    ok(c.post("/api/phones/directory", json={"entries": [{"name": "Front desk", "number": "3230"}]}))
    print("phone changes OK")


def test_ivr_files(c):
    """A service whose files aren't on the router answers and stays silent: say so, or copy them."""
    listed, copy, copied = A._list_local_media, A._ivr_copy, []
    A._list_local_media = lambda: [{"name": n, "size": 1, "flash_path": n} for n in ("playback.tcl", "song.au")]
    A._ivr_copy = lambda sess, files: (copied.extend(files) or list(files), [])
    try:
        app = ok(c.get(f"/api/ivr?device={VG}"))["apps"][0]
        assert app["missing"] == [{"path": "playback.tcl", "name": "playback.tcl"}], app    # welcome.au is there
        save = lambda **k: ok(c.post("/api/ivr/app", json={"device": VG, "app": {        # noqa: E731
            "name": "song", "script": "playback.tcl", "params": {"playback-file": "flash:/song.au"}, **k}}))
        r = save()
        assert r["ok"] and copied == ["playback.tcl", "song.au"] == r["copied"], r
        r = save(params={"playback-file": "flash:/nowhere.au"})
        assert not r["ok"] and r["errors"][0]["command"] == "flash:/nowhere.au", r
        copied.clear()
        ok(c.post("/api/ivr/app", json={"device": VG, "delete": True, "app": {"name": "song", "script": "x.tcl"}}))
        assert not copied
    finally:
        A._list_local_media, A._ivr_copy = listed, copy
    assert A.ivrmod.files_of({"script": "flash0:a.tcl", "params": {"p": "flash0:/b/c.au", "q": "3"}}) == ["a.tcl", "b/c.au"]
    text = "Directory of flash0:/\r\n\r\n   12  -rw-  521  May 31 2026 19:26:52 +00:00  a.tcl\r\nDirectory of flash0:/b\r\n   13  -rw-  9  May 31 2026 19:26:52 +00:00  c.au\r\n"
    assert A.ivrmod.parse_flash_listing(text) == {"a.tcl": 521, "b/c.au": 9}
    print("ivr files OK")


def test_console(c):
    """The console follows config mode, and show still works inside it."""
    assert show(c, "configure terminal")["prompt"] == "BELL-VG(config)#"
    assert show(c, "interface GigabitEthernet0/0")["prompt"].startswith("BELL-VG(config-if")
    r = show(c, "show version")
    assert "uptime is" in r["output"] and "(config" in r["prompt"], r
    assert show(c, "end")["prompt"] == "BELL-VG#"
    # the shared session left in config mode doesn't break the other pages
    show(c, "configure terminal")
    ok(c.post("/api/refresh", json={"device": VG}))
    assert ok(c.get(f"/api/t1?device={VG}"))["controllers"]
    print("console OK")


def test_secrets(c):
    s = ok(c.get("/api/settings"))
    text = json.dumps(s)
    stored = json.load(open(A.CONFIG_PATH))
    for d in stored["devices"]:
        d.update(login_username="admin", login_password="router-secret", snmp_community="read-secret")
    A.save_settings(stored)
    s = ok(c.get("/api/settings"))
    text = json.dumps(s)
    text += json.dumps(ok(c.get(f"/api/dialplan?device={VG}")))
    text += json.dumps(ok(c.get(f"/api/siptrunk?device={VG}"))) + json.dumps(ok(c.get("/api/unifi/config")))
    for secret in ("router-secret", "read-secret", "trunk-secret", "unifi-secret"):
        assert secret not in text, secret
    # the form comes back masked: passwords stay, a retyped one changes
    s["devices"][0]["login_password"] = "new-secret"
    ok(c.post("/api/settings", json={"devices": s["devices"]}))
    now = json.load(open(A.CONFIG_PATH))
    assert now["devices"][0]["login_password"] == "new-secret"
    assert now["devices"][1]["login_password"] == "router-secret"
    assert now["devices"][1]["snmp_community"] == "read-secret"
    assert now["sip_trunk"]["password"] == "trunk-secret"
    assert oct(os.stat(A.CONFIG_PATH).st_mode & 0o777) == "0o600"
    # a password somebody clears is cleared
    s["devices"][1]["login_password"] = ""
    ok(c.post("/api/settings", json={"devices": s["devices"]}))
    assert json.load(open(A.CONFIG_PATH))["devices"][1]["login_password"] == ""
    for d in now["devices"]:
        d.update(login_username="", login_password="")
    A.save_settings(now)
    print("secrets OK")


def test_sign_in():
    new = A.app.test_client
    login = lambda c, u, p: c.post("/api/login", json={"user": u, "password": p})   # noqa: E731
    inside = lambda c: c.get("/api/devices").status_code == 200                     # noqa: E731
    c = new()
    assert ok(c.get("/api/devices"))["user"] is None                # no accounts: open
    # the first account needs a password, is an admin, and closes the door
    assert c.post("/api/users", json={"name": "joe"}).status_code == 400
    assert c.post("/api/users", json={"name": "joe", "password": "short"}).status_code == 400
    assert c.post("/api/users", json={"name": "../x", "password": "long enough"}).status_code == 400
    ok(c.post("/api/users", json={"name": "Joe", "password": "open sesame"}))
    assert ok(c.get("/api/devices"))["user"] == {"name": "joe", "admin": True}
    out = new()
    r = out.get("/api/devices")
    assert r.status_code == 401 and r.get_json()["login"], r.data
    r = out.get("/")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login.html?next="), r.headers
    assert out.post("/api/users", json={"name": "me", "password": "let me in please"}).status_code == 401
    for path in ("/login.html", "/style.css", "/theme.js"):
        assert out.get(path).status_code == 200, path
    # a phone has nowhere to type a password
    assert out.get("/api/xml/menu.xml").status_code == 200
    assert out.get("/api/prov/spadir.xml").status_code == 200
    # ... but those paths don't reach anything else
    for path in ("/api/media/../../config.json", "/api/media/%2e%2e/config.json",
                 "/api/prov/../settings", "/api/prov/..%2f..%2fconfig.json",
                 "/api/media/../../data/users.json", "/api/media/..%2f..%2fdata%2fusers.json"):
        r = out.get(path)
        assert r.status_code != 200 or not (b"devices" in r.data or b"scrypt" in r.data), (path, r.status_code)
    # nothing readable is stored, and nothing about hashes goes to the browser
    text = open(A._users.path).read()
    assert "open sesame" not in text and oct(os.stat(A._users.path).st_mode & 0o777) == "0o600"
    assert "hash" not in c.get("/api/account").get_data(as_text=True)

    # a second user gets a temporary password that only lets them choose their own
    temp = ok(c.post("/api/users", json={"name": "sam"}))["password"]
    sam = new()
    assert login(sam, "sam", "wrong").status_code == 401 and login(sam, "nobody", temp).status_code == 401
    assert ok(login(sam, " Sam ", temp))["must_change"]
    assert not inside(sam) and sam.get("/").status_code == 302
    assert sam.post("/api/settings", json={"app_host": "x"}).status_code == 401
    pw = lambda b, cur, n: b.post("/api/account/password", json={"current": cur, "new": n})  # noqa: E731
    assert pw(sam, temp, temp).status_code == 400 and pw(sam, "wrong", "sam's own one").status_code == 400
    assert pw(sam, temp, "short").status_code == 400 and not inside(sam)
    ok(pw(sam, temp, "sam's own one"))
    assert inside(sam) and login(new(), "sam", temp).status_code == 401
    # not an admin: own password yes, other people no
    assert ok(sam.get("/api/account"))["users"] is None
    for r in (sam.post("/api/users", json={"name": "x"}), sam.post("/api/users/joe", json={"reset": True}),
              sam.post("/api/users/sam", json={"admin": True}), sam.delete("/api/users/joe")):
        assert r.status_code == 403, r.data
    # RADIUS: an admin makes the users, others only see who there is, and no secret shows
    pw1 = ok(c.post("/api/radius/users", json={"name": "caller", "new": True, "kind": "dialup"}))["password"]
    pw2 = ok(c.post("/api/radius/users", json={"name": "tech", "new": True, "kind": "maintainer"}))["password"]
    sec = ok(c.post("/api/radius/clients", json={"address": "192.0.2.1", "name": "gw", "kind": "gear"}))["secret"]
    typed = ok(c.post("/api/radius/users", json={"name": "typed", "new": True, "kind": "maintainer", "password": "typed-by-hand"}))
    assert typed["password"] is None, "a typed password came back"
    ok(c.delete("/api/radius/users/typed"))
    for r in (sam.post("/api/radius/users", json={"name": "x", "new": True, "kind": "dialup"}), sam.get("/api/radius/users/caller"),
              sam.delete("/api/radius/users/caller"), sam.post("/api/radius/server", json={"on": True}),
              sam.post("/api/radius/clients", json={}), sam.post("/api/radius/chassis", json={"device": "x"}),
              sam.post("/api/radius/gear", json={"device": VG})):
        assert r.status_code == 403, r.data
    for who in (sam, c):
        text = who.get("/api/radius").get_data(as_text=True)
        assert '"tech"' in text and not any(x in text for x in (pw1, pw2, sec, "scrypt")), text
    assert ok(c.get("/api/radius/users/caller"))["password"] == pw1 and ok(c.get("/api/radius/users/tech"))["password"] is None
    assert c.post("/api/radius/users", json={"name": "caller", "new": True, "kind": "dialup"}).status_code == 400
    gear = [{"transport": "ssh", "ssh": {"host": "192.0.2.5"}, "telnet": {"host": "192.0.2.6"}, "login_username": "app", "login_password": "p1"},
            {"transport": "telnet", "telnet": {"host": "192.0.2.6"}, "login_username": "app", "login_password": "p2"},
            {"transport": "telnet", "telnet": {"host": "192.0.2.6"}, "login_username": "", "login_password": "p3"},
            {"transport": "serial", "serial": {"port": "x"}, "login_username": "app", "login_password": "p4"}]
    assert A._own_logins("192.0.2.5", gear) == [("app", "p1")] and A._own_logins("192.0.2.6", gear) == [("app", "p2")]
    assert A._own_logins("127.0.0.1") == [] and A._dev_host(DEVS[0]) == "127.0.0.1" and A._dev_host(gear[3]) is None
    assert c.post("/api/radius/gear", json={"device": VG, "preview": True}).status_code == 409      # server is off
    # one login everywhere: admins only, never the chassis, and the one being tried is let in by RADIUS
    assert sam.get("/api/security/login").status_code == sam.post("/api/security/login", json={"router": VG}).status_code == 403
    assert VG in [d["id"] for d in ok(c.get("/api/security/login"))["devices"]]
    assert c.post("/api/security/login", json={"router": VG, "user": "admin", "password": "short"}).status_code == 400
    got = c.post("/api/security/login", json={"router": VG, "user": "admin", "preview": True})
    assert "users" in ok(got) and got.get_json()["remove"] == [u for u in got.get_json()["users"] if u != "admin"], got.data
    A._new_logins["192.0.2.5"] = ("admin", "new")
    assert A._own_logins("192.0.2.5", gear) == [("admin", "new"), ("app", "p1")]
    A._new_logins.clear()
    # what was typed into the password boxes isn't shown again
    sent = c.post("/api/security/apply", json={"device": VG, "section": "passwords", "what": {
        "enable_secret": "typed-1", "local_user": {"name": "joe", "password": "typed-2"}, "console_password": "typed-3"}})
    assert "enable secret ***" in ok(sent)["commands"] and "typed-" not in sent.get_data(as_text=True), sent.data
    ok(c.delete("/api/radius/users/caller"))
    # changing a password signs that user's other browsers out, nobody else's
    A._login_limiter.clear("ip:127.0.0.1")
    sam2 = new()
    assert not ok(login(sam2, "sam", "sam's own one"))["must_change"]
    ok(pw(sam2, "sam's own one", "sam's next one"))
    assert inside(sam2) and not inside(sam) and inside(c)
    # so does a reset; the temporary password comes back once
    temp = ok(c.post("/api/users/sam", json={"reset": True}))["password"]
    assert not inside(sam2) and ok(login(sam, "sam", temp))["must_change"]
    # the last admin can't be lost
    assert c.delete("/api/users/joe").status_code == 400
    assert c.post("/api/users/joe", json={"admin": False}).status_code == 400
    ok(c.post("/api/users/sam", json={"admin": True}))
    ok(c.post("/api/users/sam", json={"admin": False}))
    ok(c.delete("/api/users/sam"))
    assert not inside(sam) and login(new(), "sam", temp).status_code == 401
    ok(c.post("/api/logout"))
    assert not inside(c)
    # guessing gets slowed down, even with the right one at the end
    for _ in range(5):
        login(c, "joe", "guess")
    assert login(c, "joe", "open sesame").status_code == 429
    A._login_limiter.clear("ip:127.0.0.1")
    # the command for when you're locked out; the running app notices
    r = subprocess.run([sys.executable, "-m", "router.users", "reset", "joe"], text=True,
                       capture_output=True, cwd=os.path.join(sandbox.HERE, ".."))
    assert r.returncode == 0, r.stderr
    assert ok(login(c, "joe", r.stdout.split()[-1]))["must_change"]
    # a damaged file locks everybody out, it doesn't let everybody in
    open(A._users.path, "w").write("{")
    A.app.testing, was = False, A.app.testing
    assert new().get("/api/devices").status_code == 500
    A.app.testing = was
    os.remove(A._users.path)
    # the shared password of an older version becomes the user "admin"
    s = A.load_settings()
    s["ui_password"] = "older"
    A.save_settings(s)
    A._adopt_shared_password()
    assert "ui_password" not in json.load(open(A.CONFIG_PATH))
    assert not ok(login(c, "admin", "older"))["must_change"] and inside(c)
    ok(c.post("/api/account/webapp", json={"https": False, "app_host": " 10.0.0.9 "}))
    assert ok(c.get("/api/account"))["app_host"] == "10.0.0.9"
    ok(c.post("/api/account/webapp", json={"https": False, "app_host": ""}))
    os.remove(A._users.path)
    print("sign-in OK")


def test_map(c):
    assert not ok(c.get("/api/netmap")).get("graph")            # nothing until Discover
    m = ok(c.post("/api/netmap/refresh", json={}))
    nodes = {n["key"]: n for n in m["graph"]["nodes"]}
    assert nodes[VG]["online"] and not nodes["barn-rt"]["online"], nodes["barn-rt"]
    assert nodes["SEP00AABBCC3230"]["kind"] == "phone" and nodes["Polycom-3231"]["kind"] == "phone"
    ok(c.post("/api/netmap/layout", json={"positions": {VG: {"x": 10, "y": 20}}}))
    m = ok(c.get("/api/netmap"))
    assert m["positions"][VG] == {"x": 10, "y": 20} and m["discovered_at"]
    assert len(m["graph"]["nodes"]) == len(nodes)
    print("map OK")


def test_switch_ports(c):
    d = ok(c.get("/api/switch/overview?device=core-sw"))
    ports = {p["port"]: p for p in d["ports"]}
    assert len(ports) == 6 and ports["Gi1/0/4"]["status"] == "err-disabled", ports
    assert ports["Gi1/0/5"]["poe_power"] == 6.3 and "SEP00AABBCC3230" in ports["Gi1/0/5"]["neighbor"]
    assert [v["id"] for v in d["vlans"]] == [10, 20, 30, 40, 50, 60, 70, 80]
    # shutting a port says so in its description, and enabling it takes that back
    from router.switch import shut_description as sd, shut_message
    IF = "interface GigabitEthernet1/0/9\r\n description printer, a name longer than 18 letters \r\n%s switchport access vlan 10\r\nend"
    up, shut = IF % "", (IF % " shutdown\r\n").replace("printer", "UNUSED | printer")
    long = "printer, a name longer than 18 letters"
    assert sd(up, True, None, "UNUSED") == sd(up, True, long, "UNUSED") == "UNUSED | " + long
    assert sd(up, True, "mine", "UNUSED") is None and sd(up, False, None, "UNUSED") is None and sd(up, True, None, "") is None
    assert sd("interface Gi1\n", True, None, "UNUSED") == "UNUSED" and sd("interface Gi1\n description UNUSED\n", True, None, "UNUSED") is None
    assert sd(shut, False, None, "UNUSED") == sd(shut, False, None, "OFF", ["UNUSED"]) == sd(shut, False, None, "", ["UNUSED"]) == long
    assert sd("interface Gi1\n description UNUSED\n shutdown\n", False, None, "UNUSED") == ""
    assert sd(shut, True, None, "OFF", ["UNUSED"]) is None and sd(IF % " shutdown\r\n", False, None, "UNUSED") is None
    for bad in ("what?", "a | b", "x" * 61):
        assert c.post("/api/settings", json={"port_shut": {"message": bad}}).status_code == 400, bad
    assert ok(c.post("/api/settings", json={"port_shut": {"message": " NOT  IN USE "}}))["settings"]["port_shut"] == \
        {"message": "NOT IN USE", "keep_old": True, "earlier": ["UNUSED"]}
    assert sd(up, True, None, "UNUSED", (), False) == "UNUSED" and sd(up, True, "mine", "UNUSED", (), False) is None
    assert sd(shut, False, None, "UNUSED", (), False) == long       # shut while they were still kept
    s = ok(c.post("/api/settings", json={"port_shut": {"keep_old": False}}))["settings"]["port_shut"]
    assert s == {"message": "NOT IN USE", "keep_old": False, "earlier": ["UNUSED"]}, s
    r = ok(c.post("/api/switch/port", json={"device": "core-sw", "port": "Gi1/0/6", "set": {"enabled": False}}))
    assert r["described"].startswith("NOT IN USE") and r["commands"][1] == " description " + r["described"] and " shutdown" in r["commands"], r
    r = ok(c.post("/api/switch/port", json={"device": "core-sw", "port": "Gi1/0/6", "set": {"enabled": False, "description": "mine"}}))
    assert r["described"] is None and " description mine" in r["commands"], r
    ok(c.post("/api/settings", json={"port_shut": {"message": "UNUSED", "keep_old": True}}))
    assert ok(c.get("/api/switch/overview?device=core-sw"))["port_shut"]["message"] == "UNUSED"
    assert ok(c.get("/api/interfaces?device=" + VG))["port_shut"]["keep_old"] is True
    print("switch ports OK")


def test_call_audit(c):
    """Read the voice gateway, link its T1 to a phone company, audit."""
    d = ok(c.get("/api/callaudit"))
    assert d["last"] is None and VG in [r["id"] for r in d["routers"]], d
    r = c.post("/api/callaudit/config", json={"systems": [{"name": "Telco", "numbers": "20x"}]})
    assert r.status_code >= 400 and "20x" in r.get_json()["error"], r.get_json()
    conf = ok(c.post("/api/callaudit/config", json={
        "systems": [{"name": "Telco", "numbers": "2000-2009, 411"}],
        "codes": {f"dev:{VG}": "bell"},
        "circuits": [{"type": "T1", "a": {"place": f"dev:{VG}", "port": "T1 0/3/0:23"},
                      "z": {"place": "sys:telco"}}]}))["config"]
    assert conf["circuits"][0]["num"] == 101 and conf["circuits"][0]["a"]["port"] == "0/3/0", conf
    before = show(c, "show running-config")["output"]
    rep = ok(c.post("/api/callaudit/run", json={"refresh": True}))
    how = {r["id"]: r["how"] for r in rep["routers"]}
    assert how[VG] == "live" and how["barn-rt"] == "none", how      # BARN-RT is off
    names = {p["name"]: p["numbers"] for p in rep["places"]}
    assert names["Telco"] == 11, names
    vg = next(p for p in rep["places"] if p["id"] == VG)
    assert "3200-3201" in vg["list"] and "3230-3231" in vg["list"], vg
    assert rep["t"] and ok(c.get("/api/callaudit"))["last"]["summary"] == rep["summary"]
    # one call, step by step, and a number that doesn't exist yet
    t = ok(c.post("/api/callaudit/trace", json={"from": "3201", "to": "3200"}))["paths"]
    assert t[0]["status"] == "ok" and "rings 3200" in t[0]["reason"], t
    assert c.post("/api/callaudit/trace", json={"from": "9", "to": "3200"}).status_code == 400
    assert c.post("/api/callaudit/run", json={"number": "3277"}).status_code == 400
    one = ok(c.post("/api/callaudit/run", json={"number": "3277", "add_to": VG}))
    assert one["added"]["commands"][1] == " destination-pattern 3277", one["added"]
    assert ok(c.get("/api/callaudit"))["last"]["number"] is None      # not saved over the full one
    assert show(c, "show running-config")["output"] == before, "the audit changed the router"
    # the circuit's ID, and putting it on the router
    row = ok(c.get("/api/callaudit"))["circuits"]["rows"][0]
    assert row["id"] == "101/T1/BELL/TELCO" and row["labels"] == {"ok": 0, "all": row["labels"]["all"]}, row
    assert [r["id"] for r in row["rides"]] == ["101/HDLC/BELL/TELCO", "101/PRI/BELL/TELCO"], row
    plan = ok(c.post("/api/circuits/labels", json={"preview": True}))["routers"]
    cmds = next(r for r in plan if r["device"] == VG)["commands"]
    assert "controller T1 0/3/0" in cmds and " description 101/T1/BELL/TELCO to Telco" in cmds, cmds
    assert not any("dial-peer" in x for x in cmds), cmds
    assert show(c, "show running-config")["output"] == before, "a preview changed the router"
    done = ok(c.post("/api/circuits/labels", json={"router": VG}))
    row = done["circuits"]["rows"][0]
    assert done["ok"] and row["labels"]["ok"] == row["labels"]["all"] > 1, (done["errors"], row)
    assert "101/PRI/BELL/TELCO" in show(c, "show running-config")["output"]

    # listening to the T1: nobody else has its keepalive
    A.LISTEN_SEC = 1
    got = ok(c.post("/api/circuits/find", json={}))
    assert got["found"] == [] and got["missed"] == [], got
    assert [(x["place"], x["port"]) for x in got["alone"]] == [(f"dev:{VG}", "0/3/0")], got

    # what explains the result survives a restart, when nothing is in memory
    rep = ok(c.post("/api/callaudit/run", json={"refresh": True}))
    A._audit_cache.clear()
    assert ok(c.get("/api/callaudit"))["last"]["unlisted"] == rep["unlisted"], rep["unlisted"]

    # the suggested fixes go out only on request, and only if the router is
    # still what the audit saw
    rep = ok(c.post("/api/callaudit/run", json={"refresh": True}))
    assert [f["device"] for f in rep["fix"]["commands"]] == [VG], rep["fix"]
    send = lambda t: c.post("/api/callaudit/apply", json={"router": VG, "t": t})    # noqa: E731
    assert send(1).status_code == 409                               # an older audit
    for line in ("configure terminal", "dial-peer voice 78 pots", "end"):
        show(c, line)
    r = send(rep["t"])
    assert r.status_code == 409 and "changed" in r.get_json()["error"], r.data
    rep = ok(c.post("/api/callaudit/run", json={"refresh": True}))
    saved = len(A._backups.versions(VG))
    r = ok(send(rep["t"]))
    assert r["ok"] and len(A._backups.versions(VG)) == saved + 1, r["errors"]
    bad = lambda r: r["summary"]["fail"] + r["summary"]["warn"]                     # noqa: E731
    assert bad(ok(c.post("/api/callaudit/run", json={"refresh": True}))) == rep["fix"]["after"]["fail"] < bad(rep)

    # a page that hasn't seen a new device can't wipe it out by saving
    devs = ok(c.get("/api/settings"))["devices"]
    r = c.post("/api/settings", json={"devices": devs[1:], "known": [d["id"] for d in devs[1:]]})
    assert r.status_code == 409 and devs[0]["name"] in r.get_json()["error"], r.data
    ok(c.post("/api/settings", json={"devices": devs, "known": [d["id"] for d in devs]}))
    print("call audit OK")


def test_deactivate(c):
    """A deactivated device keeps its settings, and nothing gets through to it."""
    def switch(off):
        devs = ok(c.get("/api/settings"))["devices"]
        next(d for d in devs if d["id"] == VG)["off"] = off
        ok(c.post("/api/settings", json={"devices": devs, "known": [d["id"] for d in devs]}))
    listed = lambda path, key: {d["id"]: d for d in ok(c.get(path))[key]}          # noqa: E731
    before = A.hub.device_conf(VG)
    held = A.hub.session(VG)                    # a request that is still at it
    held.run("show clock")
    switch(True)
    assert not held.connected and VG not in A.hub.sessions
    for ask in (lambda: held.run("show clock"), lambda: A.hub.session(VG), lambda: A._poll_traffic(VG),
                lambda: A._in_use(A.hub.device_conf(VG))):
        try:
            ask()
            raise SystemExit("it got through")
        except A.RouterError as e:
            assert "deactivated" in str(e), e
    r = c.post("/api/command", json={"command": "show clock", "device": VG})
    assert r.status_code == 502 and "deactivated" in r.get_json()["error"], r.data
    assert listed("/api/devices", "devices")[VG]["off"] and VG not in listed("/api/monitoring", "devices")
    ok(c.get(f"/api/state?device={VG}"))
    assert listed("/api/backups", "devices")[VG]["versions"], "its backups stay readable"
    assert VG not in [r["device"] for r in A.run_backups()]
    assert VG not in [d["id"] for d in A.ios_devices()] and VG in [d["id"] for d in A.ios_devices(off=True)]
    nodes = ok(c.get("/api/netmap"))["graph"]["nodes"]
    assert [n["device_id"] for n in nodes if n["deactivated"]] == [VG], nodes
    assert A.hub.default_id("router") == VG, "the phone pages must not turn to another router"
    switch(False)
    assert {**A.hub.device_conf(VG), "off": None} == {**before, "off": None}, "its settings are still there"
    assert show(c, "show clock")["prompt"] == "BELL-VG#"
    print("deactivate OK")


def test_app_host(c):
    """The address baked into phone files is the configured one."""
    s = A.load_settings()
    s["app_host"] = "192.0.2.80"
    A.save_settings(s)
    r = ok(c.get(f"/api/phones/xmlurls?device={VG}"))
    assert "192.0.2.80" in json.dumps(r), r
    print("app host OK")


try:
    time.sleep(0.5)
    client = A.app.test_client()
    test_phone_pages(client)
    test_phone_changes(client)
    test_ivr_files(client)
    test_console(client)
    test_secrets(client)
    test_map(client)
    test_switch_ports(client)
    test_call_audit(client)
    test_deactivate(client)
    test_app_host(client)
    test_sign_in()
    print("ALL PASS")
finally:
    fake.kill()
