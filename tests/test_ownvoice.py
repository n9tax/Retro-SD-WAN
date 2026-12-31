"""Your own recordings on the time and temperature line: which pieces, cutting a long
recording, joining them, and that only what changed is made again.

    .venv/bin/python tests/test_ownvoice.py
"""
import array
import json
import math
import os
import random
import re
import sys
sys.path.insert(0, __file__.rsplit("/", 1)[0])
import sandbox                                      # noqa: E402  before app
from router import ownvoice as O, pbx, timetemp as T      # noqa: E402
from router.generate import ValidationError         # noqa: E402

R = T.RATE
rnd = random.Random(1)


def refused(f, *a):
    try:
        f(*a)
    except ValidationError as e:
        return str(e)
    raise AssertionError("should have been refused")


def quiet(s, noise=0):
    return array.array("h", (rnd.randint(-noise, noise) if noise else 0 for _ in range(int(R * s))))


def hum(s, hz, loud=9000):
    return array.array("h", (int(loud * math.sin(2 * math.pi * hz * i / R)) for i in range(int(R * s))))


def pitch(x):
    return sum(a < 0 <= b for a, b in zip(x, x[1:])) / (len(x) / R)


# ---- the pieces say what the clips say
plain = lambda s: re.sub(r"[^a-z' ]", "", s.lower().replace("-", " ")).split()      # noqa: E731
for clip, text in T.phrases().items():
    said = " ".join("oh" if p == "oh" else O.SAY[p] for p in O.parts(clip))
    assert plain(said) == plain(text), (clip, text, said)
short, bank = O.pieces("short", "Hi there"), O.pieces("bank")
assert len(short) == 38 and short[:2] == ["words", "temp"] and len(bank) == 45 and len(set(bank)) == 45
used = lambda clips: {p for c in clips for p in O.parts(c)}      # noqa: E731
assert used(T.phrases()) == set(bank)
assert used(c for c in T.phrases() if c == "temp" or c[0] in "hm" and c[1:3].isdigit() or re.fullmatch(r"t-?\d+", c)) == set(short) - {"words"}
every = [n for p in ["words", *bank] for n in O.names(p, "Hi there")]
assert len(every) == len(set(every)), "a file name means one piece"
assert "40" in O.names("n40") and "forty" in O.names("n40") and "am" in O.names("am") and "hithere" in O.names("words", "Hi there")
print("pieces OK")

# ---- a long recording, with a noisy room, a click, and words that have a gap of their own
x, want = quiet(.8, 60), []
for i in range(12):
    f = 200 + 40 * i
    want.append(f)
    x += hum(.35, f, 3000 + 500 * i)
    if i % 3 == 0:
        x += quiet(.2, 60) + hum(.3, f, 4000)
    x += quiet(.9 + .1 * (i % 4), 60)
    if i == 5:
        x[-R // 3] = 20000
got = O.split(x, 12)
assert [round(pitch(g[2000:8000]) / 20) for g in got] == [f // 20 for f in want], "in order, nothing lost"
assert all(.35 < len(g) / R < 1 for g in got) and len(got[0]) > len(got[1]) + R * .3, "a gap inside a piece isn't a cut"
rms = [math.sqrt(sum(v * v for v in g) / len(g)) for g in got]
assert max(rms) / min(rms) < 1.5, ("equally loud", rms)
assert all(abs(g[0]) < 5 and abs(g[-1]) < 5 for g in got), "no clicks at the ends"
assert "has 13 pieces, and I hear 12" in refused(O.split, x, 13) and "I hear 12" in refused(O.split, x, 11)
refused(O.split, quiet(3, 30), 2)
assert len(O.split(x[:R], 1)) == 1
print("cutting OK")

# ---- kept, joined, removed
own = O.Own(os.path.join(sandbox.HOME, "data", "clockvoice"))
assert own.clips(T.phrases()) == {} and own.secs("n1") is None
for pid, f in (("n40", 300), ("n2", 500), ("am", 700)):
    own.put(pid, "", T.wav(quiet(.5) + hum(.3, f) + quiet(.7)))
assert .3 <= own.secs("n40") <= .4, "the quiet is cut off"
made = own.clips({**T.phrases(), "words": "Hi"}, "Hi")
assert set(made) == {"h02", "m02AM", "m40AM", "m42AM"} - {"m02AM"}, set(made)      # no "oh" yet
m = own.make("m42AM")
third = len(m) // 3
assert [round(pitch(m[k * third + 2500:k * third + 6500]) / 50) for k in range(3)] == [6, 10, 14]
own.put("words", "Hi", T.wav(hum(.5, 300)))
assert "words" in own.clips(["words"], "Hi") and not own.clips(["words"], "Ho"), "other words, another recording"
refused(own.put, "words", "", T.wav(hum(.5, 300)))
for bad in (b"", b"RIFFxxxx", T.wav(quiet(1)), T.wav(hum(21, 300))):
    refused(own.put, "n1", "", bad)
for bad in ("../x", "n21", "x"):
    refused(own.put, bad, "", T.wav(hum(.5, 300)))
own.remove("n2")
own.remove("n2")
assert "m42AM" not in own.clips(T.phrases())
print("joining OK")

# ---- the line's clips
AST = os.path.join(sandbox.HOME, "asterisk")
for d in ("etc/asterisk/app", "var/greetings", "tts/piper"):
    os.makedirs(f"{AST}/{d}")
with open(f"{AST}/tts/piper/piper", "w") as f:
    f.write(f"""#!{sys.executable}
import json, math, struct, sys, wave
for l in sys.stdin:
    j = json.loads(l)
    open({AST + '/said'!r}, "a").write(j["text"] + "\\n")
    with wave.open(j["output_file"], "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)
        w.writeframes(b"".join(struct.pack("<h", int(20000 * math.sin(i / 20))) for i in range(2205)))
    print(j["output_file"], flush=True)
""")
os.chmod(f"{AST}/tts/piper/piper", 0o755)
open(f"{AST}/tts/voice.onnx", "w").close()


class Fake(pbx.Asterisk):
    def run(self, command, timeout=10):
        text = self.read(["extensions.conf"])["extensions.conf"]
        if m := re.match(r"dialplan show (\S+)$", command):
            part = text.split(f"\n[{m[1]}]\n")[1].split("\n[")[0]
            return "".join(f"  '{e}' =>  1. x()  [a:1]\n" for e in re.findall(r"^exten => ([^,]+),1,", part, re.M))
        return "System uptime: 5\n" if "uptime" in command else ""


def said():
    """What the computer had to say since the last look."""
    try:
        with open(AST + "/said") as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []
    finally:
        open(AST + "/said", "w").close()


p = pbx.Pbx(os.path.join(sandbox.HOME, "data", "pbx.json"), Fake(AST), wait=0)
DIR = f"{AST}/var/greetings/clock-5905"
size = lambda c: os.path.getsize(f"{DIR}/{c}.sln24") / 2 / R      # noqa: E731
line = {"kind": "clock", "words": "Hi", "style": "short"}
p.add_lines("5905", **line)
p.clock.round()
assert len(said()) == len(T.phrases()) + 1 and not p.read()["lines"][0]["own"], "recordings aren't used unless asked for"
old = p.read()["lines"][0]
del old["own"]                                      # a line saved before there were recordings
p.clock._clips(old)
p.edit_line("5905", **line, own=True)
p.clock.round()
assert said() == [] and size("words") > .7 and size("m40AM") > .6 and size("h04") < .3, "mine are in, the rest stayed"
old = os.stat(DIR + "/m40AM.sln24").st_mtime_ns
own.put("n2", "", T.wav(hum(.3, 500)))
p.clock.round()
assert said() == [] and size("m42AM") > .9
p.clock.round()
own.remove("am")
p.clock.round()
assert sorted(said()) == sorted([T.phrases()["m40AM"], T.phrases()["m42AM"]]), "the computer takes those over again"
p.edit_line("5905", **{**line, "words": "Ho"}, own=True)
p.clock.round()
assert said() == ["Ho"]
# too slow for the beep
for pid in ("n2", "seconds", "and", "am", "n10"):
    own.put(pid, "", T.wav(hum(1.6, 300)))
p.clock.round()
assert p.status()["lines"][0]["now"]["error"] is None, "the short version has no beep"
p.edit_line("5905", **{**line, "style": "bank"}, own=True)
for _ in range(2):
    p.clock.round()
    assert "beep comes late" in (p.status()["lines"][0]["now"]["error"] or ""), "said as long as it is so"
said()
p.edit_line("5905", **line, own=False)
p.clock.round()
assert len(said()) > 5 and json.load(open(DIR + "/ready"))["own"] == {} and p.status()["lines"][0]["now"]["error"] is None
print("line OK")

# ---- over the web
import app as A                                     # noqa: E402
A._pbx = p
c = A.app.test_client()
U = "/api/pbx/clock/own"
r = c.get(U + "?style=short&words=Ho").json["pieces"]
assert len(r) == 38 and r[0]["say"] == "Ho" and r[0]["secs"] is None and next(x for x in r if x["id"] == "n40")["secs"]
assert c.post(U + "/words?words=Ho", data=T.wav(hum(.4, 300)), content_type="audio/wav").json["secs"]
assert c.get(U + "/words?words=Ho").data[:4] == b"RIFF" and c.get(U + "/words?words=He").status_code == 400
assert c.post(U + "/n3", data=b"no", content_type="audio/wav").status_code == 400 and c.get(U + "/n99").status_code == 400
assert c.delete(U + "/words?words=Ho").json == {"secs": None}
x = quiet(.3)
for i in range(38):
    x += hum(.2, 300 + 5 * i) + quiet(.7)
assert c.post(U + "?style=short&words=Ho", data=T.wav(x[:-R * 3]), content_type="audio/wav").status_code == 400
assert c.get(U + "/words?words=Ho").status_code == 400, "a list that doesn't fit changes nothing"
r = c.post(U + "?style=short&words=Ho", data=T.wav(x), content_type="audio/wav").json["pieces"]
assert all(p["secs"] for p in r)
said()
s = c.post("/api/pbx/clock/sample", json={"words": "Ho", "style": "short", "own": True})
assert s.data[:4] == b"RIFF" and said() == [], "all of it is mine"
c.post("/api/pbx/clock/sample", json={"words": "Ho", "style": "short"})
assert len(said()) == 5
print("web OK\nALL PASS")
