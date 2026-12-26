"""The call audit's model of IOS call routing (router/callaudit.py):

    .venv/bin/python tests/test_callaudit.py

Three made-up routers: CASE (road case, dial plan written by the app's own
generator), HUB (the other end of its T1, and of the phone company's) and
BARN (reached from HUB over SIP). Each test breaks one thing and expects the
audit to name it, and the suggested commands to clear it.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox                                            # noqa: E402,F401
from router import cabling as cab                         # noqa: E402
from router import callaudit as ca                        # noqa: E402
from router import circuits as ck                         # noqa: E402
from router import dialplan                               # noqa: E402
from router.generate import ValidationError               # noqa: E402
from router.parser import parse_running_config            # noqa: E402

PRI = """controller T1 {p}
 pri-group timeslots 18-24
interface Serial{p}:23
 isdn switch-type primary-ni
 isdn incoming-voice voice
{extra}voice-port {p}:23
"""


def jack(port, number):
    return (f"voice-port {port}\ndial-peer voice {number} pots\n destination-pattern {number}\n"
            f" port {port}\n")


CASE = ("version 15.0\nhostname CASE\ninterface GigabitEthernet0/0\n ip address 192.0.2.9 255.255.255.0\n"
        + PRI.format(p="0/3/0", extra="")
        + jack("0/0/0", 3200) + jack("0/0/1", 3201) + "voice-port 0/0/2\n"
        + "voice register global\n mode cme\n source-address 192.0.2.9 port 5060\n"
          "voice register dn 1\n number 3230\nvoice register pool 1\n id mac 0000.0000.0001\n number 1 dn 1\n")
CASE = ca.apply_text(CASE, dialplan.generate_dial_plan(parse_running_config(CASE), {
    "trunk_port": "0/3/0:23", "access_digit": "7", "unknown_to_trunk": True})[0])

HUB = ("version 15.0\nhostname HUB\ninterface GigabitEthernet0/1\n ip address 192.0.2.2 255.255.255.0\n"
       "voice service voip\n allow-connections sip to sip\n"
       + PRI.format(p="0/2/0", extra=" isdn protocol-emulate network\n") + PRI.format(p="0/3/0", extra="")
       + jack("1/0/0", 1000) + jack("1/0/1", 1001) + "voice-port 1/0/2\n"
       + """dial-peer voice 899 pots
 incoming called-number .
 direct-inward-dial
 port 0/2/0:23
dial-peer voice 32 pots
 destination-pattern 32..
 port 0/2/0:23
 forward-digits all
dial-peer voice 41 voip
 destination-pattern 41..
 session protocol sipv2
 session target ipv4:192.0.2.4
dial-peer voice 20 pots
 destination-pattern 2...
 port 0/3/0:23
 forward-digits all
dial-peer voice 411 pots
 destination-pattern 411$
 port 0/3/0:23
 forward-digits all
""")
BARN = ("version 15.0\nhostname BARN\ninterface GigabitEthernet0/1\n ip address 192.0.2.4 255.255.255.0\n"
        + jack("0/0/0", 4100)
        + "dial-peer voice 1 voip\n destination-pattern [1-3]...\n session protocol sipv2\n"
          " session target ipv4:192.0.2.2\n"
          "dial-peer voice 2 voip\n destination-pattern 411$\n session protocol sipv2\n"
          " session target ipv4:192.0.2.2\n")
# 411 isn't four digits, so the app's "unknown extensions" peer misses it
CASE += "dial-peer voice 411 pots\n destination-pattern 411$\n port 0/3/0:23\n forward-digits all\n"

TRUNKS = {"case|0/3/0:23": "hub|0/2/0:23", "hub|0/3/0:23": "sys:telco"}
TELCO = [{"id": "telco", "name": "Telco", "host": "", "numbers": ["2000", "2130", "411"]}]


def net(case=CASE, hub=HUB, barn=BARN, live=None, trunks=TRUNKS, systems=TELCO):
    live = live or {}
    return ca.Network([ca.Node("case", "CASE", case, live.get("case")),
                       ca.Node("hub", "HUB", hub, live.get("hub")),
                       ca.Node("barn", "BARN", barn, live.get("barn"))], trunks, systems)


def codes(rep):
    return {i["code"] for i in rep["issues"]}


def trace(n, dev, frm, to, live=False):
    s = next(s for s in n.nodes[dev].sources if s["number"] == frm)
    return n.judge(to, n.call(dev, s, to, live))


def test_patterns():
    P = ca.Pattern
    assert P("1005").match("10055") and not P("1005$").match("10055") and not P("1005").match("100")
    assert P("[0-68-9]...").full("1005") and not P("[0-68-9]...").full("7005")
    assert P("7T").match("79") and not P("7T").full("79")
    # the order a real 2911 listed these in
    assert P("9...").rank() < P("..........").rank() and P("7..........").rank() < P("7T").rank()
    assert ca.parse_numbers("1000-1002, 0411 7") == ["1000", "1001", "1002", "0411", "7"]
    assert ca.ranges(["411", "1001", "1000", "1003"]) == "411, 1000-1001, 1003"
    for bad in ("12-9", "abc", "1-99999999"):
        try:
            ca.parse_numbers(bad)
            raise SystemExit(f"{bad} was accepted")
        except ValidationError:
            pass
    n = ca.Node("x", "X", "voice translation-rule 1\n rule 1 /^7\\(.*\\)/ /\\1/\n rule 2 reject /^900/\n"
                          " rule 3 /^55/ /66/\nvoice translation-profile P\n translate called 1\n")
    assert n.rewrite("P", "called", "7411") == "411" and n.rewrite("P", "called", "9001") is None
    assert n.rewrite("P", "called", "5512") == "6612" and n.rewrite(None, "called", "1") == "1"
    print("patterns OK")


def test_good():
    n = net()
    rep = ca.report(n)
    # the one thing wrong with this network is what unused numbers do
    assert rep["summary"]["fail"] == 0 and rep["summary"]["ok"] > 40, (rep["summary"], rep["issues"])
    r = trace(n, "case", "3200", "4100")
    assert r["code"] == "ok" and r["end"] == ("node", "barn", "4100"), r
    assert [h["router"] for h in r["hops"]] == ["CASE", "HUB", "HUB", "BARN", "BARN"], r["hops"]
    assert trace(n, "barn", "4100", "3230")["end"] == ("node", "case", "3230")
    assert trace(n, "case", "3230", "411")["end"] == ("sys", "telco", "411")
    print("good network OK")


def test_unused_numbers():
    """32.. comes to CASE, whose catch-all sends unknown extensions back."""
    rep = ca.report(net())
    i = [i for i in rep["issues"] if i["code"] == "looprisk"]
    assert i and any("3202-3229" in x["dst_text"] for x in i), rep["issues"]
    case = next(c for c in rep["fix"]["commands"] if c["device"] == "case")["commands"]
    assert " destination-pattern 32.." in case and " huntstop" in case, case
    assert rep["fix"]["after"]["fail"] == 0 and rep["fix"]["left"] == [], rep["fix"]["left"]
    print("unused numbers OK")


def expect(code, fix_has=None, fixed=True, **kw):
    rep = ca.report(net(**kw))
    assert code in codes(rep), (code, codes(rep), [i["reason"] for i in rep["issues"]])
    text = "\n".join(l for c in rep["fix"]["commands"] for l in [c["name"]] + c["commands"])
    if fix_has:
        assert fix_has in text, (code, text)
    if fixed:
        assert rep["fix"]["after"]["fail"] + rep["fix"]["after"]["warn"] == 0, \
            (code, text, rep["fix"]["left"])
    return rep


def test_faults():
    # HUB has no way to BARN: everyone but BARN's own calls fails there
    r = expect("nomatch", "destination-pattern 41..", hub=HUB.replace("destination-pattern 41..",
                                                                     "destination-pattern 49.."))
    assert "session target ipv4:192.0.2.4" in str(r["fix"]["commands"])
    # the T1 peer eats the 32: CASE gets "00"
    r = expect("nomatch", "HUB\ndial-peer voice 32 pots\n forward-digits all",
               hub=HUB.replace(" destination-pattern 32..\n port 0/2/0:23\n forward-digits all\n",
                               " destination-pattern 32..\n port 0/2/0:23\n"))
    # same towards the phone company, which would be handed "130"
    expect("mangled", "forward-digits all",
           hub=HUB.replace(" destination-pattern 2...\n port 0/3/0:23\n forward-digits all\n",
                           " destination-pattern 2...\n port 0/3/0:23\n"))
    # no direct-inward-dial: the caller hears a second dial tone
    expect("nodid", "direct-inward-dial", hub=HUB.replace(" direct-inward-dial\n", ""))
    # 41 completes before anyone can dial 4100 or 411
    r = expect("cutoff", fixed=False, hub=HUB + "dial-peer voice 7 pots\n destination-pattern 41\n port 0/3/0:23\n")
    assert any("stops listening after 2 digits" in i["reason"] for i in r["issues"])
    # equal peers, one of them dead
    r = expect("random", fixed=False, hub=HUB + "dial-peer voice 8 pots\n destination-pattern 41..\n")
    assert r["summary"]["fail"] == 0 and r["summary"]["warn"] > 0
    # ...but with a preference it's only ever a fallback
    rep = ca.report(net(hub=HUB + "dial-peer voice 8 pots\n destination-pattern 41..\n preference 5\n"))
    assert "random" not in codes(rep)
    # a blocked range
    expect("blocked", fixed=False, case=CASE + "dial-peer voice 950 pots\n destination-pattern 21..\n huntstop\n")
    # class of restriction
    cor = ("dial-peer cor custom\n name far\ndial-peer cor list NEED\n member far\ndial-peer cor list NONE\n")
    expect("cor", fixed=False, barn=cor + BARN.replace(" port 0/0/0\n", " port 0/0/0\n corlist incoming NONE\n")
           .replace(" destination-pattern [1-3]...\n", " destination-pattern [1-3]...\n corlist outgoing NEED\n"))
    # 15.1+ refuses strangers
    expect("trust", fixed=False, hub=HUB.replace("ipv4:192.0.2.4", "dns:barn.example").replace(
        "version 15.0", "version 15.4") + "ip host barn.example 192.0.2.4\n")
    print("faults OK")


def test_allow_connections():
    n = net(hub=HUB.replace(" allow-connections sip to sip\n", "")
            + "dial-peer voice 9 voip\n destination-pattern 5...\n session protocol sipv2\n"
              " session target ipv4:198.51.100.1\n",
            barn=BARN.replace("[1-3]...", "[1-35]..."))
    r = trace(n, "barn", "4100", "5000")
    assert r["code"] == "allow", r
    assert trace(n, "hub", "1000", "5000")["code"] == "ok"      # analog to SIP needs nothing
    assert n.systems["auto:198.51.100.1"]["auto"]
    print("allow-connections OK")


def test_translation():
    """BARN dials 8 + number; its profile takes the 8 off again."""
    barn = BARN.replace("destination-pattern [1-3]...", "destination-pattern 8[1-3]...\n"
                        " translation-profile outgoing STRIP8") + (
        "voice translation-rule 8\n rule 1 /^8/ //\nvoice translation-profile STRIP8\n translate called 8\n")
    s = net(barn=barn)
    r = s.call("barn", s.nodes["barn"].sources[0], "83200")
    assert r["end"] == ("node", "case", "3200"), r
    print("translation OK")


def test_live():
    """A T1 that's down is a different answer from a missing route."""
    up = {"l1": "ACTIVE", "l2": "MULTIPLE_FRAME_ESTABLISHED", "up": True}
    off = {"l1": "DEACTIVATED", "l2": "TEI_ASSIGNED", "up": False}
    rep = ca.report(net(live={"hub": {"isdn": {"0/2/0:23": off, "0/3/0:23": up}}}))
    assert rep["summary"]["down"] and not rep["summary"]["fail"], rep["summary"]
    assert any("T1 0/2/0:23 on HUB is down" in i["reason"] for i in rep["issues"])
    # a second way round is used instead
    alt = HUB + ("dial-peer voice 33 voip\n destination-pattern 32..\n preference 2\n"
                 " session protocol sipv2\n session target ipv4:192.0.2.9\n")
    n = net(hub=alt, live={"hub": {"isdn": {"0/2/0:23": off}}})
    assert trace(n, "hub", "1000", "3200")["hops"][0]["text"].startswith("dial peer 32 ")
    r = trace(n, "hub", "1000", "3200", live=True)
    assert r["code"] == "ok" and "192.0.2" not in r["reason"], r
    assert r["hops"][0]["peer"] == 33, r["hops"]
    # a SIP phone that isn't signed in
    n = net(live={"case": {"sip": {}}})
    assert trace(n, "hub", "1000", "3230", live=True)["code"] == "down"
    st = ca.parse_isdn_status("ISDN Serial0/2/0:23 interface\n    Layer 1 Status:\n\tACTIVE\n"
                              "    Layer 2 Status:\n\tTEI = 0, State = MULTIPLE_FRAME_ESTABLISHED\n")
    assert st == {"0/2/0:23": up}, st
    print("live state OK")


UP = {"l1": "ACTIVE", "l2": "MULTIPLE_FRAME_ESTABLISHED", "up": True}
OFF = {"l1": "DEACTIVATED", "l2": "TEI_ASSIGNED", "up": False}


def test_wrong_turns():
    """Calls that do go somewhere, just not to the right place."""
    has = lambda rep, name: next((c["commands"] for c in rep["fix"]["commands"]     # noqa: E731
                                  if c["name"] == name), [])
    # HUB sends all of 4... to the phone company: BARN's 41 needs a longer match
    wide = HUB.replace("destination-pattern 41..", "destination-pattern 49..") + (
        "dial-peer voice 4 pots\n description old block\n destination-pattern 4...\n port 0/3/0:23\n"
        " forward-digits all\n")
    rep = expect("wrong", "destination-pattern 41..", hub=wide)
    assert any("4100" in c and "old block" in c for c in rep["fix"]["cautions"]), rep["fix"]["cautions"]
    # two equal patterns, one to the wrong place: that one becomes the fallback
    rep = expect("random", hub=HUB + "dial-peer voice 8 pots\n destination-pattern 41..\n port 0/3/0:23\n"
                                     " forward-digits all\n")
    assert has(rep, "HUB") == ["dial-peer voice 8 pots", " preference 1", "exit"], has(rep, "HUB")
    # an outside line on 4 + 10 digits: the new pattern stays narrow, and ends in $
    rep = expect("nomatch", hub=HUB.replace("destination-pattern 41..", "destination-pattern 49..")
                 + "dial-peer voice 9 voip\n destination-pattern 4..........\n session target ipv4:198.51.100.1\n")
    assert " destination-pattern 410.$" in has(rep, "HUB"), has(rep, "HUB")
    assert any("4.........." in c and "analog phone" in c for c in rep["fix"]["cautions"]), rep["fix"]["cautions"]
    n = net(hub=ca.apply_text(HUB.replace("destination-pattern 41..", "destination-pattern 49.."), has(rep, "HUB"))
            + "dial-peer voice 9 voip\n destination-pattern 4..........\n session target ipv4:198.51.100.1\n")
    assert n.call("barn", n.nodes["barn"].sources[0], "4100")["end"][1] == "barn"
    assert trace(n, "case", "3230", "4100")["code"] == "ok"
    # numbers side by side share a pattern
    assert ca._cover(["201", "202", "203", "208", "0", "411"], [], 2) == ["0$", "20[1-38]$", "411$"]
    assert sorted(ca._cover(["4201", "4202", "4207", "2600", "2900"], ["4203", "2700", "4300"], 2)) == \
        ["2[69]..", "420[127]"]
    # a phone system without a circuit isn't thousands of failures, it's one remark
    rep = ca.report(net(trunks={"case|0/3/0:23": "hub|0/2/0:23"}))
    assert rep["islands"] == [{"name": "Telco", "numbers": 3}] and not rep["summary"]["fail"], rep["summary"]
    print("wrong turns OK")


def test_sleeping_peer():
    """What a dead T1 hides: the call works today, and won't once it's up."""
    spare = PRI.format(p="0/1/0", extra="") + ("dial-peer voice 77 pots\n destination-pattern .\n"
                                              " direct-inward-dial\n port 0/1/0:23\n")
    state = {"0/2/0:23": UP, "0/3/0:23": UP}
    rep = ca.report(net(hub=HUB + spare, live={"hub": {"isdn": dict(state, **{"0/1/0:23": OFF})}}))
    assert not rep["summary"]["fail"], rep["summary"]
    i = next(i for i in rep["issues"] if i["code"] == "asleep")
    assert "dial peer 77" in i["reason"] and "incoming called-number" in i["reason"], i
    cmds = next(c for c in rep["fix"]["commands"] if c["name"] == "HUB")["commands"]
    assert cmds[:3] == ["dial-peer voice 77 pots", " no destination-pattern .", " incoming called-number ."], cmds
    raw = ca.apply_text(HUB + spare, cmds)
    assert " destination-pattern .\n" not in raw, raw[-300:]
    # with it up, those calls really do fail
    rep = ca.report(net(hub=HUB + spare, live={"hub": {"isdn": dict(state, **{"0/1/0:23": UP})}}))
    assert rep["summary"]["fail"], rep["summary"]
    print("sleeping peer OK")


def test_cabling():
    """Keepalives give away what is plugged into what."""
    text = lambda ago, i=(9, 90), o=(9, 90): (                                       # noqa: E731
        f"  Last input 00:00:{ago:02d}, output never, output hang never\n     {i[0]} packets input, {i[1]} bytes, "
        f"0 no buffer\n     {o[0]} packets output, {o[1]} bytes, 0 underruns\n")
    assert cab.parse(text(22, (3247, 12987), (3251, 12999))) == (22, (3247, 12987, 3251, 12999))
    assert cab.parse("  Last input never, output never\n")[0] is None and cab.parse("  Last input 2w3d, x")[0] is None

    def port(key, network, phase, step=0.9, every=30, **kw):
        p, t = cab.Port(key, network), 1000.0 + len(key[0]) * 0.13
        while t < 1062:
            p.heard(t, t + 0.1, text(int((t + 0.05 - phase) % every), **kw))
            t += step
        return p
    a, b, c, d = ("hub", "0/0:23"), ("hub", "0/1:23"), ("left", "1/0:23"), ("right", "1/0:23")
    got = cab.match([port(a, True, 5.0, 1.3), port(b, True, 5.6, 1.3), port(c, False, 5.6), port(d, False, 5.0),
                     port(("hub", "2/0:23"), True, 1, every=10)])
    assert sorted(got["pairs"]) == [(a, d), (b, c)] and got["alone"] == [("hub", "2/0:23")], got
    # exactly in step, but the packet counts tell them apart
    n1, n2 = {"i": (4000, 16000), "o": (4004, 16012)}, {"i": (700, 2800), "o": (700, 2800)}
    back = {"i": n1["o"], "o": n1["i"]}
    got = cab.match([port(a, True, 5, **n1), port(b, True, 5, **n2), port(c, False, 5, **n2), port(d, False, 5, **back)])
    assert sorted(got["pairs"]) == [(a, d), (b, c)] and not got["unsure"], got
    # nothing to tell them apart: it says so instead of guessing
    got = cab.match([port(a, True, 5), port(b, True, 5), port(c, False, 5), port(d, False, 5)])
    assert not got["pairs"] and got["unsure"], got
    # two user sides can't be one cable
    assert not cab.match([port(a, False, 5), port(c, False, 5)])["pairs"]
    print("cabling OK")


def test_checks():
    n = net(case=CASE.replace("voice-port 0/0/1\n", "voice-port 0/0/1\n connection plar 5555\n"),
            hub=HUB.replace(" isdn protocol-emulate network\n", ""), barn=BARN + jack("0/0/1", 1000))
    rep = ca.report(n)
    by = {i["code"]: i for i in rep["issues"]}
    assert "both the user side" in by["link"]["reason"], by["link"]
    assert by["duplicate"]["dst_text"] == "1000", by["duplicate"]
    assert by["hotline"]["src_text"] == "3201" and by["hotline"]["dst_text"] == "5555"
    # nothing linked: the audit asks instead of guessing
    rep = ca.report(net(trunks={}))
    assert "unlinked" in codes(rep), codes(rep)
    assert not any(" port 0/" in l for c in rep["fix"]["commands"] for l in c["commands"]), rep["fix"]
    print("other checks OK")


def test_new_number():
    """The question it was built for: what does adding a number need?"""
    n = net()
    # inside a block the trunks already cover: nothing but its own line
    node, cmds, port = ca.add_number(n.nodes["case"], "3202")
    assert port == "0/0/2" and cmds[1] == " destination-pattern 3202", cmds
    rep = ca.report(ca._rebuild(n, {"case": node.raw}), "3202")
    assert rep["summary"] == {"ok": rep["summary"]["ok"], "down": 0, "warn": 0, "fail": 0}
    assert not rep["fix"]["commands"], rep["fix"]
    # in: 3 on CASE, 2 on HUB, 1 on BARN, the phone company. out: those 6 and its 3
    assert rep["summary"]["ok"] == 7 + 9, rep["summary"]
    # a new block on BARN: HUB needs a route, and so does nobody else
    node, _, _ = ca.add_number(n.nodes["barn"], "4700")
    rep = ca.report(ca._rebuild(n, {"barn": node.raw}), "4700")
    assert rep["summary"]["fail"] and [c["name"] for c in rep["fix"]["commands"]] == ["HUB"], rep["fix"]
    # one caution however many patterns it takes
    long = net(hub=HUB.replace(" destination-pattern 2...\n", " destination-pattern 29..\n")
               + "dial-peer voice 70 voip\n destination-pattern ..........\n session target ipv4:198.51.100.1\n")
    c = ca.report(long)["fix"]["cautions"]
    assert len(c) == 1 and "HUB" in c[0] and "dial peer 70" in c[0], c
    assert " destination-pattern 47.." in rep["fix"]["commands"][0]["commands"]
    assert rep["fix"]["after"]["fail"] == 0, rep["fix"]["left"]
    print("new number OK")


PLACES = {"dev:case": "CASE (2851)", "dev:hub": "HUB", "dev:barn": "BARN", "sys:telco": "Telco"}


def t1(a, z, **kw):
    return {"type": "T1", "a": dict(zip(("place", "port"), a)), "z": dict(zip(("place", "port"), z)), **kw}


def test_circuits():
    good = ck.clean([t1(("dev:case", "Serial0/3/0:23"), ("dev:hub", "0/2/0")),
                     t1(("dev:hub", "T1 0/3/0"), ("sys:telco", "")),
                     {"type": "SIP", "a": {"place": "dev:hub"}, "z": {"place": "dev:barn"}}], PLACES, [102])
    assert [c["num"] for c in good] == [101, 103, 201], good       # 102 was used once: not again
    assert good[0]["a"]["port"] == "0/3/0", good[0]
    assert ck.next_number("T1", set(range(101, 200))) == 1101
    for bad in ([t1(("dev:case", ""), ("dev:hub", "0/2/0"))], [t1(("dev:case", "0/3/0"), ("", ""))],
                [t1(("dev:case", "0/3/0"), ("dev:hub", "0/2/0")), t1(("dev:case", "0/3/0"), ("sys:telco", ""))],
                [t1(("sys:telco", ""), ("sys:telco", ""))],
                [t1(("dev:case", "0/3/0"), ("sys:telco", ""), num=101), t1(("dev:hub", "0/3/0"), ("sys:telco", ""), num=101)]):
        try:
            ck.clean(bad, PLACES)
            raise SystemExit(f"{bad} was accepted")
        except ValidationError:
            pass
    codes = ck.all_codes(PLACES, {"dev:case": "BELL"})
    assert codes == {"dev:case": "BELL", "dev:hub": "HUB", "dev:barn": "BARN", "sys:telco": "TELCO"}, codes
    assert ck.circuit_id(good[0], codes) == "101/T1/BELL/HUB"
    assert ck.circuit_id(good[0], dict(codes, **{"dev:case": "ZOO"})) == "101/T1/HUB/ZOO"

    # the circuits give the audit the same links as before, and names to use
    nodes = [ca.Node("case", "CASE", CASE), ca.Node("hub", "HUB", HUB), ca.Node("barn", "BARN", BARN)]
    links = ck.trunks(good, nodes)
    assert links == {"case|0/3/0:23": "hub|0/2/0:23", "hub|0/2/0:23": "case|0/3/0:23",
                     "hub|0/3/0:23": "sys:telco"}, links
    n = ca.Network(nodes, links, TELCO, ck.names(good))
    hops = " ".join(h["text"] for h in trace(n, "case", "3200", "4100")["hops"])
    assert "(circuit 101)" in hops and "(circuit 201)" in hops, hops

    # labels: the ID goes in front, the old words stay, a renamed end is replaced
    def resolve(node, target):
        w = n.resolve(node, target)
        return {"node": "dev:", "sys": "sys:"}.get(w[0], "") + w[1]
    items = ck.labels(n.nodes["hub"], good[0], "z", codes, resolve)
    heads = [i["header"] for i in items]
    assert heads == ["controller T1 0/2/0", "interface Serial0/2/0:23", "dial-peer voice 32 pots"], heads
    assert ck._label("101/T1/OLD/NAME road case", "101/T1/BELL/HUB", 80) == "101/T1/BELL/HUB road case"
    # a T1 also says where the other end is; own words stay, an old far end doesn't
    L = lambda old: ck._label(old, "101/T1/BELL/HUB", 80, "CASE T1 0/3/0")
    assert L("") == L("spare, no cable") == L("101/T1/OLD/NAME to HUB T1 0/9/0") == "101/T1/BELL/HUB to CASE T1 0/3/0"
    assert L("road case") == L("101/T1/OLD/NAME road case") == L(L("road case")) == \
        L("101/T1/OLD/NAME to HUB T1 0/9/0 | road case") == "101/T1/BELL/HUB to CASE T1 0/3/0 | road case"
    items = ck.labels(n.nodes["hub"], good[0], "z", codes, resolve, PLACES)
    assert items[0]["want"].startswith("101/T1/BELL/HUB to " + PLACES["dev:case"] + " T1 0/3/0"), items
    assert "dial-peer" not in " ".join(ck.label_commands(items, peers=False)) and items[2]["peer"], items
    told = ck.labels(n.nodes["hub"], dict(good[1], z={"place": "sys:telco", "port": "slot 13"}), "a", codes, resolve, PLACES)
    assert told[0]["want"].startswith("103/T1/HUB/TELCO to " + PLACES["sys:telco"] + " slot 13"), told
    # T1s on no circuit: spare when they are down, never when up or not known
    hub = ca.Node("hub", "HUB", HUB)
    assert not [i for i in ck.spares(hub, {"0/3/0"}) if i["header"].startswith("interface")], "guessed without looking"
    hub.live = {"isdn": {"0/2/0:23": {"up": False}, "0/3/0:23": {"up": False}}}
    got = ck.spares(hub, {"0/3/0"})
    assert [(i["header"], i["want"]) for i in got][:2] == [("controller T1 0/2/0", "spare, no cable"),
                                                          ("interface Serial0/2/0:23", "spare, no cable")], got
    hub.live["isdn"]["0/2/0:23"]["up"] = True
    assert not [i for i in ck.spares(hub, {"0/3/0"}) if "0/2/0" in i["header"]]
    kept = ck.spares(ca.Node("hub", "HUB", HUB.replace("controller T1 0/2/0", "controller T1 0/2/0\n description for the GPS clock"),
                             {"isdn": {"0/2/0:23": {"up": False}}}), {"0/3/0"})
    assert {i["want"] for i in kept if "0/2/0" in i["header"]} == {"for the GPS clock"}, kept
    assert [i["header"] for i in ck.labels(n.nodes["hub"], good[2], "a", codes, resolve)] == \
        ["dial-peer voice 41 voip"]
    assert not [i for i in ck.labels(n.nodes["case"], good[0], "a", codes, resolve) if "voice 901" in i["header"]]

    # with the labels on, a network with an empty list links itself up
    text = {}
    for k, c, e in (("case", good[0], "a"), ("hub", good[0], "z"), ("hub", good[1], "a")):
        raw = text.get(k) or n.nodes[k].raw
        text[k] = ca.apply_text(raw, ck.label_commands(ck.labels(n.nodes[k], c, e, codes, resolve, PLACES)))
    nodes = [ca.Node(k, k.upper(), text.get(k, BARN)) for k in ("case", "hub", "barn")]
    auto = ck.found(nodes, codes, ["sys:telco"], set())
    assert ck.trunks(auto, nodes) == links, auto
    row = ck.rows(good, nodes, PLACES, codes, resolve, {101})[0]
    assert row["labels"]["ok"] == row["labels"]["all"] and not row["found"], row
    assert [r["id"] for r in row["rides"]] == ["101/PRI/BELL/HUB"], row
    st = ck.parse_int_desc("Interface   Status         Protocol Description\nSe0/2/0:1   up             down     x\n"
                           "Gi0/2       admin down     down\nGi0/1       up             up       y\n")
    assert st == {"se0/2/0:1": "down", "gi0/2": "down", "gi0/1": "up"}, st
    nodes[0].live = {"ints": st}
    assert ck._int_state(nodes[0], "GigabitEthernet0/1") == "up"
    print("circuits OK")


for t in (test_circuits, test_patterns, test_good, test_unused_numbers, test_faults, test_allow_connections,
          test_translation, test_live, test_wrong_turns, test_sleeping_peer, test_cabling, test_checks, test_new_number):
    t()
print("ALL PASS")
