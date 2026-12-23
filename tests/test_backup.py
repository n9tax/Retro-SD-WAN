"""Config backups, offline: the version store, and the app's runs against
the simulated network.

    .venv/bin/python tests/test_backup.py
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox   # noqa: E402,F401  (keeps the real config and data out of it)

from router import backup as B   # noqa: E402

CFG = """Building configuration...

Current configuration : 1234 bytes
!
! Last configuration change at 10:00:01 CDT Mon Sep 28 2026 by admin
! NVRAM config last updated at 10:00:05 CDT Mon Sep 28 2026 by admin
!
hostname BELL-VG
!
interface GigabitEthernet0/0
 description fiber to the office
 ip address 172.30.0.1 255.255.255.252
!
ntp clock-period 17179869
end
"""


def test_store():
    root = tempfile.mkdtemp()
    s = B.BackupStore(root)
    t0 = time.mktime((2026, 9, 28, 10, 0, 0, 0, 0, -1))
    r = s.save("r1", CFG, t0)
    assert r["changed"] and r["previous"] is None and r["version"] == "20260928-100000", r
    # only volatile lines differ: no new version
    same = (CFG.replace("10:00:01", "11:22:33").replace("1234 bytes", "1240 bytes")
            .replace("17179869", "17179870"))
    r = s.save("r1", same, t0 + 60)
    assert not r["changed"] and len(s.versions("r1")) == 1, r
    # a real change
    changed = CFG.replace(" description fiber to the office", " description fiber to the office (backup)")
    changed = changed.replace("!\nntp", "!\nlogging host 10.9.9.9\n!\nntp")
    r = s.save("r1", changed, t0 + 120)
    assert r["changed"] and r["previous"] == "20260928-100000", r
    assert (r["added"], r["removed"]) == (3, 1), r
    d = s.diff("r1", r["previous"], r["version"])
    assert "- description fiber to the office" in d["diff"]
    assert "+ description fiber to the office (backup)" in d["diff"]
    assert "+logging host 10.9.9.9" in d["diff"]
    assert "Last configuration change" not in d["diff"]      # volatile lines left out
    # two saves in the same second still get distinct versions
    r2 = s.save("r1", changed + "! x\n", t0 + 120)
    assert r2["changed"] and r2["version"] > r["version"]
    # retention
    for k in range(5):
        s.save("r1", changed + f"! extra {k}\n", t0 + 1000 + k)
    s.save("r1", changed + "! last\n", t0 + 2000, keep=3)
    assert len(s.versions("r1")) == 3
    assert s.read("r1", s.versions("r1")[-1]["id"]).endswith("! last\n")
    try:
        s.read("r1", "../../etc/passwd")
        raise AssertionError("path traversal accepted")
    except ValueError:
        pass
    # state
    s.record("r1", last_ok=1.0)
    s.record("r1", error="boom")
    assert s.state()["r1"] == {"last_ok": 1.0, "error": "boom"}
    # zip: latest per device, or every version
    s.save("sw1", CFG.replace("BELL-VG", "CORE-SW"), t0)
    z = zipfile.ZipFile(io.BytesIO(s.zip({"r1": "BELL-VG", "sw1": "CORE-SW"})))
    assert sorted(n.split("_")[0] for n in z.namelist()) == ["BELL-VG", "CORE-SW"]
    z = zipfile.ZipFile(io.BytesIO(s.zip({"r1": "BELL-VG", "sw1": "sw"}, all_versions=True)))
    assert len([n for n in z.namelist() if n.startswith("BELL-VG/")]) == 3
    assert B.looks_complete(CFG) and not B.looks_complete(CFG.replace("\nend\n", "\n"))
    print("store OK")


procs = []


def test_app_runs():
    import app as A
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_ios.py"), "26001",
                          "--down", "BARN-RT"], stdout=subprocess.PIPE, text=True)
    procs.append(p)
    devs = json.loads(p.stdout.readline())
    time.sleep(0.5)
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump({"devices": devs}, tmp)
    tmp.close()
    A.CONFIG_PATH = tmp.name
    A._backups = B.BackupStore(tempfile.mkdtemp())
    c = A.app.test_client()
    r = c.post("/api/backups/run", json={}).get_json()
    res = {x["device"]: x for x in r["results"]}
    assert res["bell-vg"]["ok"] and res["bell-vg"]["changed"], res["bell-vg"]
    assert not res["barn-rt"]["ok"] and res["barn-rt"]["error"]
    summ = {d["id"]: d for d in r["devices"]}
    assert summ["bell-vg"]["versions"] == 1 and summ["barn-rt"]["error"]
    assert r["last_run"] and r["next_run"] > r["last_run"]
    # nothing changed on the devices: the second run stores nothing new
    r = c.post("/api/backups/run", json={"devices": ["bell-vg"]}).get_json()
    assert r["results"][0]["ok"] and not r["results"][0]["changed"]
    vers = c.get("/api/backups/bell-vg/versions").get_json()["versions"]
    assert len(vers) == 1
    text = c.get(f"/api/backups/bell-vg/{vers[0]['id']}").get_data(as_text=True)
    assert "hostname BELL-VG" in text and text.rstrip().endswith("end")
    d = c.get("/api/backups/bell-vg/diff").get_json()
    assert d["from"] == d["to"] and d["diff"] == ""
    z = zipfile.ZipFile(io.BytesIO(c.get("/api/backups.zip").get_data()))
    assert len(z.namelist()) == 6, z.namelist()                  # 7 devices, 1 offline
    assert c.post("/api/backups/run", json={"devices": ["nope"]}).status_code == 400
    assert c.get("/api/backups/bell-vg/19990101-000000").status_code == 404
    # one run at a time
    A._backup_lock.acquire()
    try:
        assert c.post("/api/backups/run", json={}).status_code == 409
    finally:
        A._backup_lock.release()
    os.unlink(tmp.name)
    print("app runs OK")


try:
    test_store()
    test_app_runs()
    print("ALL PASS")
finally:
    for p in procs:
        p.kill()
