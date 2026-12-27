"""The telephone directories: what is kept, where the numbers come from, two editors at once.

    .venv/bin/python tests/test_phonebook.py
"""
import os
import sys
sys.path.insert(0, __file__.rsplit("/", 1)[0])
import sandbox                                      # noqa: E402  before app
from router import phonebook as P                   # noqa: E402
from router.generate import ValidationError         # noqa: E402
from router.parser import parse_running_config      # noqa: E402


def refused(f, *a):
    try:
        f(*a)
    except ValidationError as e:
        return str(e)
    raise AssertionError("should have been refused")


L = {"id": "a", "title": " Special  numbers ", "kind": "list", "rows": [
    {"number": " 0 ", "name": "Operator"}, {"number": "", "name": "", "note": " "}, {"number": "8 + ten digits", "name": "Outside", "note": "ask\nfirst"}]}
BOOK = {"name": " Town ", "intro": "Dial 0\n  for help ", "sections": [L, {"id": "b", "kind": "tables", "map": "", "wide": 1}], "junk": 1}

# ---- what is kept
b = P.check(BOOK)
assert (b["name"], b["intro"], b["columns"], b["size"]) == ("Town", "Dial 0\nfor help", 2, "normal") and "junk" not in b
assert b["sections"][0]["rows"] == [{"number": "0", "name": "Operator", "note": ""}, {"number": "8 + ten digits", "name": "Outside", "note": "ask first"}]
assert b["sections"][1] == {"id": "b", "title": "", "note": "", "wide": True, "kind": "tables", "map": None}
assert P.check(b) == b, "checking twice changes nothing"
for bad in (None, [], {}, {"name": " "}, {**BOOK, "sections": 5}, {**BOOK, "sections": [L, L]}, {**BOOK, "sections": [{**L, "kind": "x"}]},
            {**BOOK, "sections": [{"kind": "list"}]}, {**BOOK, "sections": [None]}, {**BOOK, "sections": [{**L, "rows": [1]}]},
            {**BOOK, "columns": 9}, {**BOOK, "columns": "x"}, {**BOOK, "size": "huge"}, {**BOOK, "sections": [{**L, "id": ""}]},
            {**BOOK, "sections": [{**L, "rows": [{"number": "1"}] * 3001}]}):
    refused(P.check, bad)
print("kept OK")

# ---- the tables of a map
M = {"pods": [{"id": "p", "name": "RED", "prefix": "73"}, {"id": "q", "name": "BLUE", "prefix": "25"}], "tables": [
    {"label": "10", "pod": "p", "number": None}, {"label": "2", "pod": "p", "number": None}, {"label": "1", "pod": "q", "number": "2599"},
    {"label": "3", "pod": "q", "number": None, "fed": "Key system", "lines": ["41", "42"]}, {"label": "4", "pod": "q", "number": ""},
    {"label": "X", "pod": None, "number": "88"}]}
assert P.tables_of(M) == [{"name": "BLUE", "rows": [["1", "2599"], ["3", "41 / 42"]]}, {"name": "RED", "rows": [["2", "7302"], ["10", "7310"]]},
                          {"name": "", "rows": [["X", "88"]]}]
print("tables OK")

# ---- the numbers of the routers and the phone system
ONE = parse_running_config("""hostname one
!
dial-peer voice 1 pots
 destination-pattern 100
 port 2/0
!
dial-peer voice 2 pots
 destination-pattern 0
 port 2/1
!
dial-peer voice 3 pots
 destination-pattern 0
 port 2/2
!
dial-peer voice 4 voip
 service anac out-bound
 destination-pattern 199$
 session target loopback:rtp
!
dial-peer voice 5 pots
 description to the modems
 destination-pattern 650$
 port 0/1/0:23
!
dial-peer voice 6 pots
 description many
 destination-pattern 7...
 port 0/1/0:23
!
dial-peer voice 7 pots
 description to two
 destination-pattern 100
 port 0/1/0:23
!
dial-peer voice 8 pots
 destination-pattern 7302
 port 2/3
!
dial-peer voice 9 pots
 destination-pattern 7302
 port 2/4
!
ephone-dn 1
 number 300 no-reg primary
 name Bench
!
""")
TWO = parse_running_config("hostname two\n!\ndial-peer voice 1 pots\n description modem bank\n destination-pattern 650\n port 2/0\n!\n"
                           "dial-peer voice 2 pots\n destination-pattern 650\n port 2/1\n!\n")
PBX = {"lines": [{"ext": "500", "name": "", "kind": "echo"}, {"ext": "501", "name": "Ann", "kind": "phone"}, {"ext": "502", "name": "Gone", "kind": "tone", "off": True}],
       "groups": [{"ext": "510", "name": "Everybody"}], "menus": [{"ext": "511", "name": ""}]}
K = {k["number"]: k for k in P.known([("one", ONE), ("two", TWO)], PBX, {"7302"})}
assert list(K) == ["0", "100", "199", "300", "500", "501", "510", "511", "650", "7302"], list(K)
assert K["0"] == {"number": "0", "what": "rings 2 lines", "where": "one, 2 lines", "special": True}
assert K["100"]["where"] == "one 2/0" and not K["100"]["special"], "the phone itself, not the road to it"
assert K["199"]["what"] == "Reads back the number you call from" and K["650"]["what"] == "modem bank" and K["650"]["where"] == "two, 2 lines"
assert K["300"]["what"] == "Bench" and K["500"]["what"] == "echo test" and K["510"]["special"] and K["511"]["what"] == "menu"
assert not K["501"]["special"] and not K["7302"]["special"], "a phone and a table are no special numbers"
print("numbers OK")

# ---- over the web
import app as A                                     # noqa: E402
c = A.app.test_client()
page = c.get("/directory")
assert page.status_code == 200 and b"directory.js" in page.data and b'href="/directory"' in c.get("/").data
assert c.get("/api/phonebook").json == {"books": [], "book": None, "maps": []}
one = c.post("/api/phonebook/save", json={"book": BOOK}).json["book"]
assert one["rev"] == 1 and one["name"] == "Town"
two = c.post("/api/phonebook/save", json={"book": {**one, "intro": "new"}, "id": one["id"], "rev": 1}).json["book"]
assert two["rev"] == 2 and two["id"] == one["id"]
r = c.post("/api/phonebook/save", json={"book": one, "id": one["id"], "rev": 1})
assert r.status_code == 409 and "directory" in r.json["error"]
r = c.post("/api/phonebook/save", json={"book": BOOK})
assert r.status_code == 400 and "already a directory called Town" in r.json["error"]
assert c.post("/api/phonebook/save", json={}).status_code == 400
other = c.post("/api/phonebook/save", json={"book": {**BOOK, "name": "House"}}).json["book"]
assert c.get("/api/phonebook").json["book"]["id"] == other["id"] and c.get("/api/phonebook?id=" + one["id"]).json["book"]["intro"] == "new"
assert c.get("/api/phonebook?id=none").json["book"] is None
A._showmaps.save({"name": "Hall", "pods": [{"id": "p", "name": "RED", "prefix": "73", "x": 0, "y": 0}],
                  "tables": [{"id": "t", "x": 0, "y": 0, "w": 30, "h": 72, "label": "1", "pod": "p", "number": None}]})
assert c.get("/api/phonebook").json["maps"][0]["pods"] == [{"name": "RED", "rows": [["1", "7301"]]}]
assert c.get("/api/phonebook/known").json == {"numbers": []}
assert c.post("/api/phonebook/delete", json={"id": one["id"]}).json["books"] == [{"id": other["id"], "name": "House"}]
assert c.post("/api/phonebook/delete", json={"id": one["id"]}).status_code == 400
assert "phonebook.json" in os.listdir(os.path.join(sandbox.HOME, "data"))
print("web OK\nALL PASS")
