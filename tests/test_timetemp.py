"""The time and temperature line: what is said, how a call runs through the dial plan,
where the temperature comes from, and that a new voice never leaves callers in silence."""
import array
import datetime
import json
import math
import os
import re
import sys
import time
import urllib.error
import zoneinfo
sys.path.insert(0, __file__.rsplit("/", 1)[0])
import sandbox                                      # noqa: E402  before app
from router import pbx, timetemp                    # noqa: E402
from router.generate import ValidationError         # noqa: E402

AST = os.path.join(sandbox.HOME, "asterisk")
for d in ("etc/asterisk/app", "var/greetings", "tts/piper", "tts/voices"):
    os.makedirs(f"{AST}/{d}")
# a voice that hums; it notes what it was asked
with open(f"{AST}/tts/piper/piper", "w") as f:
    f.write(f"""#!{sys.executable}
import json, math, struct, sys, wave
open({AST + '/asked'!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
for l in sys.stdin:
    j = json.loads(l)
    if "break" in j["text"]: sys.exit(1)
    with wave.open(j["output_file"], "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)
        w.writeframes(bytes(4000) + b"".join(struct.pack("<h", int(20000 * math.sin(i / 20))) for i in range(4410)) + bytes(4000))
    print(j["output_file"], flush=True)
""")
os.chmod(f"{AST}/tts/piper/piper", 0o755)
for v in ("voice", "voices/bryce", "voices/ann"):
    open(f"{AST}/tts/{v}.onnx", "w").close()


class Fake(pbx.Asterisk):
    said = []

    def run(self, command, timeout=10):
        self.said.append(command)
        text = self.read(["extensions.conf"])["extensions.conf"]
        if m := re.match(r"dialplan show (\S+)$", command):
            part = text.split(f"\n[{m[1]}]\n")[1].split("\n[")[0]
            return "".join(f"  '{e}' =>  1. x()  [a:1]\n" for e in re.findall(r"^exten => ([^,]+),1,", part, re.M))
        return "System uptime: 5\n" if "uptime" in command else ""


def refused(f, *a, **k):
    try:
        f(*a, **k)
    except ValidationError as e:
        return str(e)
    raise AssertionError("should have been refused")


# ---- every word it needs
P = timetemp.phrases()
assert P["h08"] == "eight" and P["m42AM"] == "forty-two A.M." and P["m05PM"] == "oh five P.M." and P["m00AM"] == "o'clock A.M."
assert P["s00"] == "exactly." and P["s55"] == "and fifty-five seconds."
assert (P["t0"], P["t1"], P["t-1"], P["t-12"]) == ("zero degrees.", "one degree.", "one below zero.", "twelve below zero.")
assert (P["t100"], P["t101"], P["t130"]) == ("one hundred degrees.", "one hundred one degrees.", "one hundred thirty degrees.")
assert len(set(P.values())) == len(P)
print("words OK")

# ---- the weather: made-up answers from the Weather Service
now = int(time.time())
stamp = lambda ago: datetime.datetime.fromtimestamp(now - ago, datetime.timezone.utc).isoformat()    # noqa: E731
asked, C, down = [], [(None, 60), (-18.0, 300), (20.0, 3900)], [None]


def get(self, what):
    asked.append(what)
    if down[0]:
        raise down[0]
    if "/" in what:
        return {"features": [{"properties": {"temperature": {"value": c}, "timestamp": stamp(ago)}} for c, ago in C]}
    if what == "KNOT":
        raise urllib.error.HTTPError(what, 404, "no", {}, None)
    return {"properties": {"name": {"KAAA": "Town A; Airport", "KBBB": "Town B"}[what],
                           "timeZone": {"KAAA": "America/Chicago", "KBBB": "America/Indiana/Indianapolis"}[what]}}


timetemp.Weather._get = get
w = timetemp.Weather(os.path.join(sandbox.HOME, "data", "w.json"))
assert w.latest("KAAA") == (0, now - 300), "a report without a temperature is passed over; -18.0 C is 0 F, not -0.4"
for c, f in ((4, 39), (-40, -40), (37.8, 100), (0, 32), (-17.5, 1)):
    C[:] = [(c, 60)]
    assert w.latest("KAAA")[0] == f, c
C[:] = [(99, 60)]
refused(w.latest, "KAAA")
C[:] = []
assert "no temperature" in refused(w.latest, "KAAA")
C[:] = [(4, 600)]
assert w.station("aaa")["airport"] == "KAAA"
assert "knows no airport KNOT" in refused(w.station, "KNOT")
for bad in ("", "../x", "K AA", "KAAAA"):
    refused(w.station, bad)
down[0] = OSError("no net")
assert w.station("KAAA")["zone"] == "America/Chicago", "an airport seen before needs no internet"
assert "no answer" in refused(w.station, "KBBB")
down[0] = None
print("weather OK")

# ---- the line
fake = Fake(AST)
p = pbx.Pbx(os.path.join(sandbox.HOME, "data", "pbx.json"), fake, wait=0)
p.add_lines("5905", kind="clock", name="Time", airport="aaa", words="Hello, it's Bob!", pitch="high")
l = p.read()["lines"][0]
assert (l["airport"], l["zone"], l["place"], l["pitch"], l["pace"]) == ("KAAA", "America/Chicago", "Town A Airport", "high", "normal"), l
for bad in ({"airport": "KNOT"}, {"words": "a;b"}, {"words": "${X}"}, {"words": "x" * 301}, {"pitch": "9"}, {"pace": "9"}, {"style": "9"}, {"voice": "../x"}):
    refused(p.edit_line, "5905", **{"kind": "clock", **bad})
assert p.read()["lines"][0] == l
down[0] = OSError("no net")
p.edit_line("5905", off=True)
p.edit_line("5905", off=False)
down[0] = None
assert p.read()["lines"][0] == l, "switching it needs no internet and loses nothing"
print("line OK")

# ---- a call, played by a small Asterisk
DIR = f"{AST}/var/greetings/clock-5905"


def call(start, db, ext="5905", ready=True):
    """-> (what was played, when each beep came, how long it took)"""
    text = fake.read(["extensions.conf"])["extensions.conf"]
    body = text.split(f"exten => {ext},1,")[1].split("\nexten")[0].split("\n[")[0]
    steps = [re.match(r"(?:\((\w+)\),)?(\w+)\((.*)\)$", s.strip()).groups() for s in re.split(r"\n same => n,?", body)]
    clock, var, played, beeps, i = [start], {}, [], [], 0

    def math_(x):
        if x.startswith('"'):
            a, b = x.split("=")
            return int(a == b)
        x = re.sub(r"\b0+(\d)", r"\1", x)
        assert re.fullmatch(r"[\d.+\-*%()<>=]+", x), x
        return int(eval(x))

    def fill(x):
        while True:
            y = re.sub(r"\$\{([A-Za-z]+)(?:\(([^${}\[\]]*)\))?\}", lambda m: func(m[1], m[2]), x)
            y = re.sub(r"\$\[([^\[\]$]*)\]", lambda m: str(math_(m[1])), y)
            if y == x:
                return x
            x = y

    def func(name, args):
        if args is None:
            return str(int(clock[0])) if name == "EPOCH" else var[name]
        if name == "STAT":
            return "1" if ready else ""
        if name == "DB":
            return db.get(args, "")
        if name == "CUT":
            v, sep, n = args.split(",")
            return var[v].split(sep)[int(n) - 1]
        if name == "STRFTIME":
            at, z, form = args.split(",")
            return datetime.datetime.fromtimestamp(int(at), zoneinfo.ZoneInfo(z)).strftime(form)
        if name == "IF":
            cond, rest = args.split("?", 1)
            return rest.split(":")[0 if cond == "1" else 1]
        raise AssertionError(name)
    for _ in range(5000):
        _, app_, args = steps[i]
        args = fill(args)
        i += 1
        if app_ == "Hangup":
            return played, beeps, clock[0] - start
        if app_ == "Wait":
            clock[0] += float(args)
        elif app_ == "Set":
            k, v = args.split("=", 1)
            var[k] = v
        elif app_ == "GotoIf":
            cond, to = args.split("?")
            i = next(n for n, s in enumerate(steps) if s[0] == to) if cond == "1" else i
        elif app_ == "Goto":
            i = next(n for n, s in enumerate(steps) if s[0] == args)
        elif app_ == "Playback":
            for f in args.split("&"):
                name = f.rsplit("/", 1)[1]
                assert f == f"{AST}/var/greetings/clock-{ext}/{name}" and (name in P or name in ("words", "beep")), f
                if name == "beep":
                    beeps.append(clock[0])
                played.append(name)
                clock[0] += 1.4
        elif app_ == "SayUnixTime":
            played.append(args)
        else:
            assert app_ == "Answer", app_
    raise AssertionError("never ended")


def at(hhmmss, zone="America/Chicago", day="2026-07-04"):
    return datetime.datetime.fromisoformat(f"{day}T{hhmmss}").replace(tzinfo=zoneinfo.ZoneInfo(zone)).timestamp()


t0 = at("08:41:40.3")
said, beeps, took = call(t0, {"pxtemp/KAAA": f"39:{int(t0) - 3000}"})
assert said[:3] == ["morning", "words", "tone"] and said.count("beep") == 2 and said.count("t39") == 2 and said[-1] == "bye", said
for start in (t0, t0 + 1.9, t0 + 14, at("11:59:44"), at("23:59:41.5"), at("00:59:47"), at("17:59:59"), at("08:00:01", day="2026-11-01")):
    said, beeps, took = call(start, {})
    spoken = [said[i - 3:i] for i, x in enumerate(said) if x == "beep"]
    for b, (h, m, s) in zip(beeps, spoken):
        t = datetime.datetime.fromtimestamp(b, zoneinfo.ZoneInfo("America/Chicago"))
        assert (h, m, s) == (t.strftime("h%I"), t.strftime("m%M%p"), t.strftime("s%S")) and b % 5 < .06, (h, m, s, t)
    assert not any(x.startswith("t") and x != "tone" for x in said) and took < 60, "no report yet: only the time"
assert call(at("12:00:00"), {})[0][0] == "afternoon" and call(at("18:00:00"), {})[0][0] == "evening" and call(at("00:10:00"), {})[0][0] == "morning"
assert "temp" not in call(t0, {"pxtemp/KAAA": f"39:{int(t0) - 7300}"})[0], "an old temperature isn't the current one"
assert "t-12" in call(t0, {"pxtemp/KAAA": f"-12:{int(t0)}"})[0]
assert call(t0, {}, ready=False)[0] == [",America/Chicago,IMp"], "no clips yet: Asterisk's own voice tells the time"
p.edit_line("5905", kind="clock", airport="KAAA", words="Town time", style="short")
said, beeps, took = call(at("13:04:59.2"), {"pxtemp/KAAA": f"45:{int(at('13:00:00'))}"})
assert said == ["words", "h01", "m05PM", "temp", "t45"] and not beeps, ("short: the time as it is when said", said)
assert call(t0, {})[0] == ["words", "h08", "m41AM"], "short without a report: only the time"
assert call(t0, {}, ready=False)[0] == [",America/Chicago,IMp"]
p.edit_line("5905", kind="clock", airport="KBBB", words="", style="bank")
assert p.read()["lines"][0]["zone"] == "America/Indiana/Indianapolis"
said = call(at("08:41:40"), {})[0]
assert "h09" in said and "words" not in said, "the airport sets the time zone"
print("call OK")

# ---- the clips
p.edit_line("5905", kind="clock", airport="KBBB", words="Hi there.", pitch="high")
p.clock.round()
have = {f[:-6] for f in os.listdir(DIR) if f.endswith(".sln24")}
assert have == set(P) | {"words", "beep"}, have ^ set(P)
assert oct(os.stat(DIR).st_mode & 0o7777) == "0o2750" and oct(os.stat(DIR + "/h08.sln24").st_mode & 0o777) == "0o640"
x = array.array("h", open(DIR + "/h08.sln24", "rb").read())
assert .18 < len(x) / 24000 < .30, ("the silence is cut", len(x) / 24000)
ups = sum(a < 0 <= b for a, b in zip(x, x[1:])) / (.2 / 1.09)
assert abs(ups - 22050 / (40 * math.pi) * 1.09) < 12, ("the pitch is 9% up", ups)
log = lambda: open(AST + "/asked").read().splitlines()              # noqa: E731
assert "voices/bryce.onnx" in log()[-1] and "--length_scale 1.090" in log()[-1]
assert f"database put pxtemp KBBB 39:{now - 600}" in fake.said and p.clock.status(p.read()["lines"][0])["f"] == 39
n, a = len(log()), len(asked)
p.clock.round()
assert len(log()) == n and len(asked) == a, "nothing to do: neither the voice nor the Weather Service is asked"
before = os.stat(DIR + "/h08.sln24").st_mtime_ns
p.edit_line("5905", kind="clock", airport="KBBB", words="Other words.", pitch="high")
p.clock.round()
assert len(log()) == n + 1 and os.stat(DIR + "/h08.sln24").st_mtime_ns >= before and len(asked) == a + 1
# the voice breaks: the old clips stay, the page is told, and it isn't half done
p.edit_line("5905", kind="clock", airport="KBBB", words="break", voice="ann", pitch="high")
p.clock.round()
st = p.status()["lines"][0]["now"]
assert "halfway" in st["error"] and json.load(open(DIR + "/ready"))["words"] == "Other words." and st["making"] is None
p.edit_line("5905", kind="clock", airport="KBBB", words="", voice="greetings")
p.clock.round()
assert "tts/voice.onnx" in log()[-1] and not os.path.exists(DIR + "/words.sln24") and p.status()["lines"][0]["now"]["error"] is None
down[0] = OSError("no net")
p.clock.look()
p.clock.round()
st = p.status()
assert st["lines"][0]["now"]["f"] == 39 and "no answer" in st["lines"][0]["now"]["error"], "the last report still counts"
assert st["voices"] == ["bryce", "ann"] and [x["code"] for x in st["airports"]] == ["KAAA", "KBBB"]
os.mkdir(AST + "/var/greetings/clock-x")
p.remove_lines(["5905"])
p.clock.round()
assert os.listdir(AST + "/var/greetings") == ["clock-x"], "only its own folder goes"
print("clips OK")

# ---- over the web
import app                                          # noqa: E402
app._pbx = p
c = app.app.test_client()
down[0] = None
assert c.post("/api/pbx/lines", json={"numbers": "5906", "kind": "clock", "airport": "KBBB", "words": "Hi", "pace": "quick"}).json["ok"]
assert c.post("/api/pbx/lines", json={"numbers": "5907", "kind": "clock", "airport": "KNOT"}).status_code == 400
r = c.get("/api/pbx").json
assert r["lines"][0]["pace"] == "quick" and r["kinds"]["clock"] and r["voices"][0] == "bryce"
r = c.post("/api/pbx/clock/sample", json={"voice": "ann", "pitch": "low", "words": "Hi"})
assert r.data[:4] == b"RIFF" and r.mimetype == "audio/wav" and "voices/ann.onnx" in log()[-1]
short = c.post("/api/pbx/clock/sample", json={"voice": "ann", "pitch": "low", "words": "Hi", "style": "short"})
assert short.data[:4] == b"RIFF" and len(short.data) < len(r.data)
assert c.post("/api/pbx/clock/sample", json={"words": "a;b"}).status_code == 400
print("web OK\nALL PASS")
