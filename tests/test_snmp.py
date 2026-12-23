"""SNMP polling and stored history, offline.

    .venv/bin/python tests/test_snmp.py            # everything below
    PYTHONPATH=<dir with pysnmp+pyasn1> ...        # adds the cross-check of the
                                                   # BER codec against pysnmp

1. the BER codec, and (if pysnmp is importable) against pysnmp's encoder
2. table walks against the simulator's SNMP agent (responses cut short like
   IOS's packetsize, a wrong community, an err-disabled port)
3. SNMP records -> live rates through the TrafficTracker
4. the history store: tiers, averages vs peaks, totals, retention
5. the app's choice of SNMP or CLI (auto fallback, background skips)
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox   # noqa: E402,F401  (keeps the real config and data out of it)

from router import history as H   # noqa: E402
from router import snmp as S      # noqa: E402
from router import traffic as T   # noqa: E402


def test_codec():
    # known encodings
    assert S.enc_oid("1.3.6.1.2.1.1.3.0") == bytes.fromhex("06082b06010201010300")
    assert S.enc_oid("1.3.6.1.4.1.9.9.548") == bytes.fromhex("06092b06010401090984 24".replace(" ", ""))
    assert S.enc_int(0) == b"\x02\x01\x00" and S.enc_int(128) == b"\x02\x02\x00\x80"
    assert S.enc_int(-1) == b"\x02\x01\xff"
    assert S.enc_uint(2**63, S.COUNTER64) == b"\x46\x09\x00\x80" + b"\x00" * 7
    assert S.dec_oid(bytes.fromhex("2b06010401090984 24".replace(" ", ""))) == (1, 3, 6, 1, 4, 1, 9, 9, 548)
    big = S.tlv(S.OCTET_STRING, b"x" * 300)
    assert big[:4] == b"\x04\x82\x01\x2c"
    req = S.encode_request("public", S.GETBULK, 1234, [(1, 3, 6, 1, 2, 1, 2, 2, 1, 2)],
                           non_repeaters=0, max_repetitions=10)
    m = S.decode_message(req)
    assert (m["version"], m["community"], m["type"], m["request_id"]) == (1, b"public", S.GETBULK, 1234)
    assert (m["error_status"], m["error_index"]) == (0, 10)          # bulk slots
    print("codec OK")


def test_codec_vs_pysnmp():
    try:
        from pysnmp.proto import api
        from pyasn1.codec.ber import decoder, encoder
    except ImportError:
        print("codec vs pysnmp SKIPPED (pysnmp not on PYTHONPATH)")
        return
    p = api.PROTOCOL_MODULES[api.SNMP_VERSION_2C]
    # our GETBULK request, read by pysnmp
    oids = [(1, 3, 6, 1, 2, 1, 2, 2, 1, 2), (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6)]
    pkt = S.encode_request("n1pSco!", S.GETBULK, 0x7ABCDEF0, oids, max_repetitions=25)
    msg, rest = decoder.decode(pkt, asn1Spec=p.Message())
    assert not rest
    pdu = p.apiMessage.get_pdu(msg)
    assert str(p.apiMessage.get_community(msg)) == "n1pSco!"
    assert int(p.apiBulkPDU.get_request_id(pdu)) == 0x7ABCDEF0
    assert int(p.apiBulkPDU.get_max_repetitions(pdu)) == 25
    assert [tuple(o) for o, _ in p.apiBulkPDU.get_varbinds(pdu)] == oids
    # a response built by pysnmp, read by us
    rsp = p.GetResponsePDU()
    p.apiPDU.set_defaults(rsp)
    p.apiPDU.set_request_id(rsp, 99)
    vals = [((1, 3, 6, 1, 2, 1, 1, 3, 0), p.TimeTicks(181872000)),
            ((1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6, 1), p.Counter64(2**40 + 12345)),
            ((1, 3, 6, 1, 2, 1, 2, 2, 1, 8, 1), p.Integer(2)),
            ((1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 18, 1), p.OctetString("fiber to the office")),
            ((1, 3, 6, 1, 2, 1, 4, 20, 1, 3, 10, 1, 1, 1), p.IpAddress("255.255.255.252")),
            ((1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 15, 1), p.Gauge32(1000))]
    p.apiPDU.set_varbinds(rsp, vals)
    m = p.Message()
    p.apiMessage.set_defaults(m)
    p.apiMessage.set_community(m, "n1pSco!")
    p.apiMessage.set_pdu(m, rsp)
    ours = S.decode_message(encoder.encode(m))
    assert ours["type"] == S.RESPONSE and ours["request_id"] == 99
    got = [(o, v) for o, _, v in ours["varbinds"]]
    assert got == [(vals[0][0], 181872000), (vals[1][0], 2**40 + 12345), (vals[2][0], 2),
                   (vals[3][0], b"fiber to the office"), (vals[4][0], "255.255.255.252"),
                   (vals[5][0], 1000)], got
    # the end-of-view exception pysnmp puts in a bulk response
    p.apiPDU.set_end_of_mib_error(rsp, 1)
    p.apiMessage.set_pdu(m, rsp)
    assert S.decode_message(encoder.encode(m))["varbinds"][0][1] == S.END_OF_MIB_VIEW
    print("codec vs pysnmp OK")


procs = []


def sim(port, *args):
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_ios.py"), str(port), *args],
                         stdout=subprocess.PIPE, text=True)
    procs.append(p)
    return json.loads(p.stdout.readline())


def test_walk(devs):
    by = {d["name"]: d for d in devs}
    rt = by["BELL-VG"]
    port = rt["snmp"]["port"]
    ifs, info = S.poll_interfaces("127.0.0.1", "s3cret", port, timeout=1, retries=0)
    names = [i["name"] for i in ifs]
    assert len(ifs) == 16 and names[0] == "GigabitEthernet0/0", names
    g0 = ifs[0]
    assert g0["short"] == "Gi0/0" and g0["description"] == "fiber to the office"
    assert g0["ip"] == "172.30.0.1/30" and g0["bw_kbps"] == 1000000 and g0["speed"] == "1000Mb/s"
    assert g0["status"] == "up" and g0["in_bytes"] > 10_000_000
    assert any(i["name"] == "GigabitEthernet0/1.40" and i["ip"] == "172.20.40.1/24" for i in ifs)
    assert info["name"] == "BELL-VG.lab.example" and info["uptime_s"] > 1_800_000
    # a switch: unused ports read as notconnect, the err-disabled one as such
    sw = by["CORE-SW"]
    sifs, _ = S.poll_interfaces("127.0.0.1", "s3cret", sw["snmp"]["port"], timeout=1, retries=0)
    st = {i["name"]: (i["status"], i["reason"]) for i in sifs}
    assert st["GigabitEthernet1/0/3"] == ("down", "notconnect"), st
    assert st["GigabitEthernet1/0/4"] == ("down", "err-disabled"), st
    # the whole table arrived although every response was cut at 1400 bytes
    with S.Snmp("127.0.0.1", "s3cret", port, timeout=1, retries=0) as s:
        cols = s.walk(list(S.IF_COLS.values()), max_repetitions=50)
    assert all(len(v) == 16 for v in cols.values()), {k: len(v) for k, v in cols.items()}
    # wrong community: IOS stays silent -> a timeout that says why
    t0 = time.time()
    try:
        S.poll_interfaces("127.0.0.1", "wrong", port, timeout=0.5, retries=1)
        raise AssertionError("wrong community answered")
    except S.SnmpTimeout as e:
        assert "access list" in str(e) and time.time() - t0 < 2
    # nothing listening at all
    try:
        S.poll_interfaces("127.0.0.1", "s3cret", 1, timeout=0.5, retries=0)
        raise AssertionError("closed port answered")
    except S.SnmpError:
        pass
    print("walk OK")


def test_rates(devs):
    rt = [d for d in devs if d["name"] == "BELL-VG"][0]
    tr = T.TrafficTracker()
    a, info = S.poll_interfaces("127.0.0.1", "s3cret", rt["snmp"]["port"])
    r1 = tr.ingest("rt", a, meta={"source": "snmp", "sys": info})
    assert r1["source"] == "snmp" and r1["sys"]["name"].startswith("BELL-VG")
    assert r1["interfaces"][0]["in_bps"] is None          # no average over SNMP
    time.sleep(2)
    b, _ = S.poll_interfaces("127.0.0.1", "s3cret", rt["snmp"]["port"])
    r2 = tr.ingest("rt", b, meta={"source": "snmp"})
    g0 = r2["interfaces"][0]
    assert g0["rate_src"] == "live" and 100_000 < g0["in_bps"] < 50_000_000, g0["in_bps"]
    # switching source doesn't mix counters
    r3 = tr.ingest("rt", b, meta={"source": "cli"})
    assert r3["interfaces"][0]["rate_src"] == "avg"
    print("rates OK")


def test_history():
    path = os.path.join(tempfile.mkdtemp(), "h.sqlite")
    h = H.History(path)
    t0 = int(time.time()) // 3600 * 3600 - 7200        # two hours ago, on the hour
    def res(t, a, b):
        return {"ts": t, "interfaces": [
            {"name": "Gi0/0", "rate_src": "live", "in_bps": a, "out_bps": b, "logical": False,
             "in_dps": 0.25, "out_dps": 1.5, "in_drops_delta": 15, "out_drops_delta": 90},
            {"name": "Gi0/1", "rate_src": "live", "in_bps": 10, "out_bps": 20, "logical": False,
             "in_dps": 0.0, "out_dps": 0.5, "in_drops_delta": 0, "out_drops_delta": 30},
            {"name": "Vlan10", "rate_src": "live", "in_bps": 999, "out_bps": 999, "logical": True},
            {"name": "Gi0/2", "rate_src": "avg", "in_bps": 5, "out_bps": 5, "logical": False}]}
    for k in range(60):                                # one sample a minute for an hour
        v = 1000 if k != 30 else 61000                 # one spike
        h.record("r1", res(t0 + 60 * k, v, 2 * v))
        h.record("r2", res(t0 + 60 * k + 7, 500, 500))
    step, pts = h.query("r1", "Gi0/0", t0, t0 + 3599)  # raw tier
    assert step == 60 and len(pts) == 60 and max(p[1] for p in pts) == 61000
    # the hour as 5-minute buckets: averages flatten the spike, peaks keep it
    rows = h._db.execute("SELECT t, sum_in/n, max_in FROM samples WHERE tier=1 AND dev='r1' "
                         "AND ifname='Gi0/0' ORDER BY t").fetchall()
    assert len(rows) == 12
    spike = [r for r in rows if r[2] == 61000]
    assert len(spike) == 1 and spike[0][1] == (4 * 1000 + 61000) / 5
    # device totals: physical ports only, live rates only
    step, pts = h.query("r1", H.TOTAL, t0, t0 + 3599)
    assert pts[0][1] == 1000 + 10 and pts[0][2] == 2000 + 20, pts[0]
    # two devices summed per bucket, though polled at different seconds
    step, pts = h.query_total(["r1", "r2"], t0, t0 + 3599)
    assert pts[0][1] == 1010 + 510, pts[0]
    # dropped packets/s ride the same table, keep their decimals, and total
    step, pts = h.query("r1", H.DROPS + "Gi0/0", t0, t0 + 3599)
    assert len(pts) == 60 and pts[0][1:3] == [0.25, 1.5], pts[0]
    step, pts = h.query("r1", H.DROPS + H.TOTAL, t0, t0 + 3599)
    assert pts[0][1:3] == [0.25, 2.0], pts[0]
    step, pts = h.query_total(["r1", "r2"], t0, t0 + 3599, total=H.DROPS + H.TOTAL)
    assert pts[0][1:3] == [0.5, 4.0], pts[0]
    # the overview's "dropped in the last hour": ports with drops, most first,
    # count = the per-poll deltas summed exactly, quiet ports left out
    rec = h.recent_drops(["r1"], t0, t0 + 3599)
    assert [r["if"] for r in rec] == ["Gi0/0", "Gi0/1"], rec
    assert rec[0]["count"] == 105 * 60 and rec[0]["peak_out"] == 1.5, rec[0]
    assert rec[1]["count"] == 30 * 60, rec[1]
    # a poll with nothing dropped writes no count row
    n = h._db.execute("SELECT COUNT(*) FROM samples WHERE tier = 0 AND ifname LIKE 'dropn:%'").fetchone()[0]
    assert n == 4 * 60, n
    assert rec[0]["last"] == t0 + 59 * 60, rec[0]
    assert h.recent_drops(["r1"], t0 + 3600, t0 + 7200) == []
    assert h.recent_drops([], t0, t0 + 3599) == []
    # bit rates still come back as whole numbers
    step, pts = h.query("r1", H.TOTAL, t0, t0 + 3599)
    assert isinstance(pts[0][1], int), pts[0]
    # long ranges come from the coarser tiers
    assert h._tier_for(6 * 3600) == 0 and h._tier_for(3 * 86400) == 1 and h._tier_for(90 * 86400) == 2
    step, pts = h.query("r1", "Gi0/0", t0 - 30 * 86400, t0 + 3600)
    assert step >= 3600 and pts, (step, pts)
    # retention drops old raw rows, keeps rollups
    h.retention["raw_hours"] = 1
    h.prune(force=True)
    n0 = h._db.execute("SELECT COUNT(*) FROM samples WHERE tier=0").fetchone()[0]
    n2 = h._db.execute("SELECT COUNT(*) FROM samples WHERE tier=2").fetchone()[0]
    assert n0 == 0 and n2 > 0, (n0, n2)
    print("history OK")


def test_app_polling(devs):
    import app as A
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    d_snmp = dict(devs[0])                                         # SNMP works
    d_bad = {**devs[1], "snmp_community": "wrong"}                 # auto -> CLI fallback
    d_forced = {**devs[2], "snmp_community": "wrong", "poll": "snmp"}
    d_cli = {k: v for k, v in devs[3].items() if k not in ("snmp_community", "snmp")}
    json.dump({"devices": [d_snmp, d_bad, d_forced, d_cli],
               "monitoring": {"snmp_timeout": 0.5, "snmp_retries": 0}}, tmp)
    tmp.close()
    A.CONFIG_PATH = tmp.name
    A._history = H.History(os.path.join(tempfile.mkdtemp(), "h.sqlite"))
    r = A._poll_traffic(d_snmp["id"])
    assert r["source"] == "snmp" and not A._snmp_notes.get(d_snmp["id"])
    r = A._poll_traffic(d_bad["id"])                                # falls back, says why
    assert r["source"] == "cli" and "no answer" in A._snmp_notes[d_bad["id"]]
    try:
        A._poll_traffic(d_forced["id"])
        raise AssertionError("snmp-only device fell back to the CLI")
    except A.RouterError as e:
        assert "SNMP" in str(e)
    # background: SNMP devices are read, the others declined (no logins)
    A._traffic = T.TrafficTracker()
    for dev, expect in ((d_snmp["id"], "read"), (d_bad["id"], "skip"), (d_cli["id"], "skip")):
        try:
            A._poll_traffic(dev, background=True)
            got = "read"
        except T.Skip:
            got = "skip"
        assert got == expect, (dev, got)
    # two polls a few seconds apart put live rates in the history
    time.sleep(3.2)
    A._poll_traffic(d_snmp["id"], background=True)
    step, pts = A._history.query(d_snmp["id"], H.TOTAL, time.time() - 600, time.time())
    assert pts and pts[-1][1] > 0, pts
    c = A.app.test_client()
    j = c.get(f"/api/history?device={d_snmp['id']}&range=1h").get_json()
    assert j["points"], j
    j = c.get("/api/history?scope=total&range=1h").get_json()
    assert j["points"], j
    # drops: stored from the second poll on (this fake router drops on its uplink)
    j = c.get(f"/api/history?device={d_snmp['id']}&range=1h&metric=drops").get_json()
    assert j["points"] and j["points"][-1][2] > 0, j
    j = c.get("/api/history?scope=total&range=1h&metric=drops").get_json()
    assert j["points"], j
    rec = A._recent_drops([d_snmp["id"]])
    assert any(r["if"] == "GigabitEthernet0/3" and r["count"] > 0 for r in rec), rec
    # the community string never reaches the browser
    s = c.get("/api/settings").get_json()
    assert s["devices"][0]["snmp_community"] == A._SECRET_MASK
    os.unlink(tmp.name)
    print("app polling OK")


try:
    test_codec()
    test_codec_vs_pysnmp()
    test_history()
    devs = sim(25001, "--snmp", "s3cret")
    time.sleep(0.5)
    test_walk(devs)
    test_rates(devs)
    test_app_polling(devs)
    print("ALL PASS")
finally:
    for p in procs:
        p.kill()
