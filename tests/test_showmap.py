"""Show maps: numbers, reading a drawing, keeping maps, and the live side.

    .venv/bin/python tests/test_showmap.py
"""
import io
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                   # noqa: E402

DEVS = [{"id": i, "name": i.upper(), "role": r, "transport": "telnet", "telnet": {"host": "127.0.0.1", "port": 1}, **more}
        for i, r, more in (("gw", "router", {}), ("gw2", "router", {}), ("sw", "switch", {}), ("old", "router", {"off": True}))]
sandbox.config({"devices": DEVS})
import app as A                                  # noqa: E402
from router import showmap as M                  # noqa: E402
from router.generate import ValidationError      # noqa: E402
from router.parser import parse_running_config  # noqa: E402


def refused(f, *a):
    try:
        f(*a)
    except ValidationError as e:
        return str(e)
    raise AssertionError(f"accepted: {a}")


def test_numbers():
    assert [M.dialed(n) for n in ("IBM", "Sun", "3Com", "Q", "", None)] == ["42", "78", "32", "7", "", ""]
    lines = [("6701", "ORB Table 1"), ("6702", "Orb table 2"), ("6805", "ORBIT Table 5"), ("6799", ""), ("*70", "ORB x")]
    assert M.prefix_for("orb", lines) == "67" and M.prefix_for("ORBIT", lines) == "68"      # both dial 67
    assert M.prefix_for("ORBI", lines) == "67" and M.prefix_for("", lines) == ""
    pods = {"p": {"prefix": "42"}, "q": {"prefix": ""}}
    for t, want in (({"pod": "p", "label": "7"}, "4207"), ({"pod": "p", "label": "12"}, "4212"), ({"pod": "p", "label": "A"}, ""),
                    ({"pod": "q", "label": "7"}, ""), ({"label": "7"}, ""), ({"pod": "p", "label": "7", "number": "1018"}, "1018"),
                    ({"pod": "p", "label": "7", "number": ""}, "")):
        assert M.number_of(t, pods) == want, t
    print("numbers OK")


def dxf(*things):
    out = ["0", "SECTION", "2", "HEADER", "0", "LINE", "10", "0", "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"]
    for kind, *pairs in things:
        out += ["0", kind]
        for c, v in pairs:
            out += [f"{c:>3}", str(v)]
    return "\r\n".join(out + ["0", "ENDSEC", "0", "EOF", ""])


def rect(x, y, w, h):
    return ("LWPOLYLINE", (8, "T"), (90, 4), (70, 1), *[q for a, b in ((x, y), (x + w, y), (x + w, y + h), (x, y + h)) for q in ((10, a), (20, b))])


def word(x, y, s, size=9, spot=5):
    return ("MTEXT", (8, "N"), (10, x), (20, y), (40, size), (71, spot), (1, s))


PLAN = [("LINE", (8, "W"), (10, 0), (20, 0), (11, 600), (21, 0)), ("LINE", (8, "W"), (10, 0), (20, 0), (11, 0), (21, 400)),
        ("ARC", (8, "W"), (10, 600), (20, 0), (40, 36), (50, 90), (51, 180)),
        ("LINE", (8, "DIMENSIONS"), (10, -900), (20, 0), (11, 0), (21, 0)),
        word(300, 460, r"{\fArial|b1;TEST SHOW}\PHALL A", 20), word(20, 20, "Door"),
        # a pod: two tables side by side, one standing at their end
        rect(100, 300, 96, 32), word(148, 316, "1"), rect(196, 300, 72, 32), word(232, 316, "2"),
        rect(268, 236, 32, 96), ("TEXT", (8, "N"), (10, 281), (20, 280), (40, 9), (1, "3")), word(190, 270, "IBM", 18),
        # one alone, without a name
        rect(480, 100, 72, 32), word(516, 116, "9"),
        # a second plan far away
        rect(5000, 0, 96, 32)]


def test_drawing():
    a, b = M.drawings(dxf(*PLAN), [("4201", "IBM Table 1")])
    assert a["name"] == "TEST SHOW HALL A" and len(a["tables"]) == 4 and len(b["tables"]) == 1, a
    pod, = a["pods"]
    assert (pod["name"], pod["prefix"], pod["x"], pod["y"]) == ("IBM", "42", 190, 130)
    pods = {pod["id"]: pod}
    got = {M.number_of(t, pods) or t["label"]: (t["x"], t["y"], t["w"], t["h"]) for t in a["tables"]}
    assert got == {"4201": (100, 68, 96, 32), "4202": (196, 68, 72, 32), "4203": (268, 68, 32, 96), "9": (480, 268, 72, 32)}, got
    assert len(a["walls"]) == 3 and [t["text"] for t in a["texts"]] == ["Door"]
    assert len(M.check(a)["tables"]) == 4
    # a half circle bulging to the right of the way from p to q goes through its far point
    pts = M._bulge([0, 0], [10, 0], 1)
    assert any(abs(x - 5) < .01 and abs(y + 5) < .01 for x, y in pts) and pts[-1] == [10, 0], pts
    assert "DXF" in refused(M.drawings, "hello\nworld\n") and "no tables" in refused(M.drawings, dxf(word(0, 0, "x")))
    refused(M.drawings, "")
    print("drawing OK")


def plan(name="Show"):
    return {"name": name, "walls": [[[0, 0], [600, 0]], [[1, 1]]], "texts": [{"x": 1, "y": 2, "size": 9, "text": " a  b "}],
            "pods": [{"id": "p", "name": "IBM", "prefix": "42", "x": 0, "y": 0}],
            "tables": [{"id": f"t{n}", "x": n * 96, "y": 0, "w": 96, "h": 32, "label": str(n), "pod": "p", "number": None} for n in (1, 2, 3)]}


def test_store():
    s = M.Store(os.path.join(sandbox.HOME, "maps.json"))
    assert s.list() == [] and s.get() is None and s.numbers() == set()
    a = s.save(plan())
    assert a["rev"] == 1 and len(a["walls"]) == 1 and a["texts"][0]["text"] == "a b" and s.numbers() == {"4201", "4202", "4203"}
    time.sleep(.005)
    b = s.save(plan("Other"))
    assert s.get()["id"] == b["id"] and s.get(a["id"])["name"] == "Show" and s.get("nope") is None
    a2 = s.save({**plan("Show 2")}, a["id"], 1)
    assert a2["rev"] == 2 and s.get()["id"] == a["id"] and [m["name"] for m in s.list()] == ["Show 2", "Other"]
    assert "somebody else" in refused(s.save, plan("Show 2"), a["id"], 1) and "already" in refused(s.save, plan("OTHER"))
    s.delete(b["id"])
    assert "deleted" in refused(s.save, plan("Other"), b["id"], 1) and "no such" in refused(s.delete, b["id"])

    def bad(**k):
        return refused(M.check, {**plan(), **k})
    t, p = plan()["tables"][0], plan()["pods"][0]
    bad(name=" "), bad(tables="x"), bad(tables=[t, t]), bad(tables=[{**t, "x": float("nan")}]), bad(tables=[{**t, "w": 0}])
    bad(tables=[{**t, "x": "1"}]), bad(tables=[{**t, "number": "12a"}]), bad(tables=[{}]), bad(tables=[5]), bad(walls=[[[1]]])
    bad(pods=[{**p, "prefix": "<b>"}]), bad(texts=[{}]), bad(walls=[[]] * 7000), refused(M.check, [])
    assert M.check({**plan(), "tables": [{**t, "pod": "gone"}]})["tables"][0]["pod"] is None
    fed = M.check({**plan(), "tables": [{**t, "number": None, "fed": " key  system "}]})
    assert fed["tables"][0]["fed"] == "key system" and M.check(fed) == fed and "fed" not in M.check(plan())["tables"][0]
    many = M.check({**plan(), "tables": [{**t, "number": None, "fed": "PBX", "lines": ["1997", "1998"]}, {**t, "id": "t9", "number": "5", "lines": ["6"]}]})
    assert many["tables"][0]["lines"] == ["1997", "1998"] and "lines" not in many["tables"][1] and M.check(many) == many
    assert M.numbers_on(many["tables"], {}) == {"1997", "1998", "5"}
    bad(tables=[{**t, "fed": "PBX", "lines": ["x"]}])
    pods = {x["id"]: x for x in fed["pods"]}
    assert M.number_of(fed["tables"][0], pods) == "" and M.number_of({**fed["tables"][0], "number": "1997"}, pods) == "1997"
    node = {"id": "n", "kind": "nid", "name": "IBM A", "x": 1, "y": 2, "bond": 1, "jacks": [{"table": "t1", "on": "red", "pos": 1}, {"table": "gone", "on": "blue", "pos": 2}]}
    block = {"id": "b", "kind": "block", "name": "V1", "x": 1, "y": 2, "feeds": [{"router": "GW", "port": "2/0", "count": 16}]}
    cable = {"id": "c", "kind": "red", "a": "b", "b": "n", "via": [[1, 2]], "first": 5}
    w = M.check({**plan(), "nodes": [node, block], "cables": [cable, {**cable, "id": "d", "b": "gone"}]})
    assert w["cables"] == [cable] and w["nodes"][0]["bond"] is True and len(w["nodes"][0]["jacks"]) == 1 and w["nodes"][1]["feeds"] == block["feeds"]
    assert M.check(w) == w and M.check(plan())["nodes"] == []
    assert M.check({**plan(), "stock": [50, 25, 25]})["stock"] == [25, 50] and bad(stock=["x"]) and bad(stock=5)
    bad(nodes=[{**node, "kind": "x"}]), bad(nodes=[node, node]), bad(nodes=[{**node, "jacks": node["jacks"] * 3}]), bad(nodes=[{**node, "jacks": [{"table": "t1"}]}])
    there = [{"table": "t1", "on": "red", "pos": 1, "at": [-3, 4.123]}]
    assert M.check({**plan(), "nodes": [{**node, "jacks": there}]})["nodes"][0]["jacks"][0]["at"] == [-3, 4.12]
    bad(nodes=[{**node, "jacks": [{**there[0], "at": ["x", 1]}]}]), bad(nodes=[{**node, "jacks": [{**there[0], "at": [1]}]}])
    bad(nodes=[{**block, "feeds": [{"router": "GW", "port": "x", "count": 1}]}]), bad(nodes=[{**node, "jacks": [{"table": "t1", "on": "red", "pos": 5}]}])
    bad(nodes=[node, block], cables=[{**cable, "kind": "green"}]), bad(nodes=[node, block], cables=[{**cable, "via": [[1]]}])
    print("store OK")


CONF = {"gw": """hostname GW
dial-peer voice 1 pots
 description IBM Table 1
 destination-pattern 4201
 port 1/0/0
dial-peer voice 2 pots
 description IBM Table 2
 destination-pattern 4202
 port 1/0/1
dial-peer voice 3 pots
 destination-pattern 1018
 port 1/0/2
""", "gw2": "hostname GW2\ndial-peer voice 1 pots\n description SUN Table 1\n destination-pattern 7801\n port 1/0/0\n"}


class Fake:
    def __init__(self):
        self.asked, self.down = 0, False

    def run(self, cmd, timeout=30, **_):
        if self.down:
            raise ConnectionError("it doesn't answer")
        if cmd.startswith("show voice port summary"):
            self.asked += 1
            return "1/0/0           --  fxs-ls      up    dorm on-hook  idle     y\r\n1/0/1           --  fxs-ls      up    up   off-hook idle     y"
        return ""


def test_live():
    fakes = {"gw": Fake(), "gw2": Fake()}
    A.hub.session = lambda dev: fakes[dev]
    A.hub.dev_state = lambda dev: {"parsed": parse_running_config(CONF[dev])} if dev in CONF else {}
    A.parsed_or_refresh = lambda dev, *a, **k: parse_running_config(CONF[dev])
    A.ShowWatcher.EVERY, A.ShowWatcher.KEEP = .5, 1.2
    c = A.app.test_client()
    page = c.get("/map")
    assert page.status_code == 200 and b"showmap.js" in page.data
    assert c.get("/api/showmap").json == {"maps": [], "map": None} and c.get("/api/showmap/live?id=x").status_code == 404
    assert c.get("/api/showmap/prefix?name=IBM").json == {"prefix": "42"}
    r = c.post("/api/showmap/import", data={"file": (io.BytesIO(dxf(*PLAN).encode()), "a.dxf")})
    first = r.json["drawings"][0]
    assert r.status_code == 200 and len(first["tables"]) == 4, r.data
    for data in ({}, {"file": (io.BytesIO(b"AC1032\0\0"), "a.dxf")}, {"file": (io.BytesIO(b"junk"), "a.dxf")}):
        assert c.post("/api/showmap/import", data=data).status_code == 400
    m = c.post("/api/showmap/save", json={"map": first}).json["map"]
    assert c.post("/api/showmap/save", json={"map": first, "id": m["id"], "rev": 9}).status_code == 409
    assert c.post("/api/showmap/save", json={}).status_code == 400

    def live():
        return c.get("/api/showmap/live?id=" + m["id"]).json

    d = live()
    if d["numbers"]["4201"]["state"] == "wait":
        time.sleep(.3)
        d = live()
    # only the numbers of this map, and only the router that has them is asked
    assert {n: x["state"] for n, x in d["numbers"].items()} == {"4201": "idle", "4202": "offhook"}, d
    assert d["numbers"]["4202"]["router"] == "GW" and d["routers"] == [{"name": "GW", "error": None, "read": True}]
    assert not fakes["gw2"].asked
    assert d["code"] and d["code"] == live()["code"]
    for _ in range(10):
        live()                                           # ten browsers, still one reading each time
    assert fakes["gw"].asked <= 2, fakes["gw"].asked
    # a table on a key system watches its lines, also on another router
    keys = {**m, "tables": m["tables"] + [{**m["tables"][0], "id": "key", "number": None, "fed": "PBX", "lines": ["7801"]}]}
    m = c.post("/api/showmap/save", json={"map": keys, "id": m["id"], "rev": m["rev"]}).json["map"]
    live()
    time.sleep(.3)
    assert live()["numbers"]["7801"]["router"] == "GW2" and fakes["gw2"].asked
    fakes["gw"].down = True
    time.sleep(.7)
    d = live()
    assert d["numbers"]["4201"]["stale"] and "answer" in next(r["error"] for r in d["routers"] if r["name"] == "GW"), d
    time.sleep(1.5)                                      # nobody looks: it stops
    assert not any(t.is_alive() for t in A._show_watcher.threads.values()) or A._show_watcher.got["gw"]["error"]
    fakes["gw"].down = False
    # a router that never answered: its tables wait, they aren't "without a line"
    A._show_watcher = A.ShowWatcher()
    fakes["gw"].down = True
    live()
    time.sleep(.2)
    d = live()
    assert d["numbers"]["4201"]["state"] == "wait" and next(r["error"] for r in d["routers"] if r["name"] == "GW"), d
    assert c.post("/api/showmap/delete", json={"id": m["id"]}).json == {"maps": []}
    print("live OK")


if __name__ == "__main__":
    test_numbers()
    test_drawing()
    test_store()
    test_live()
    print("ALL PASS")
