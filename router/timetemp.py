"""The time and temperature line, like the bank had: a voice says the time, beeps when it
is exactly that, and gives the temperature at an airport.

Asterisk puts each call together from short clips (hours, minutes, degrees), as the old
machines did, so a call needs neither this app nor the internet. The Clock here makes the
clips when a line is new or gets another voice, and tells Asterisk the temperature now
and then. Weather and time zone come from the National Weather Service, which is sent
nothing but the airport's code."""
import array
import datetime
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave

from router.generate import ValidationError

URL = "https://api.weather.gov/stations/"
EVERY, RETRY = 600, 120                 # seconds between looks at the weather
OLD = 2 * 3600                          # airports report hourly; older than this isn't "current"
COLDEST, HOTTEST = -60, 130
RATE = 24000                            # .sln24: raw samples, which Asterisk turns into telephone sound
LEAD, STEP = 5, 5                       # the clips from the hour to the beep fit in LEAD seconds
PITCH = {"low": .93, "normal": 1.0, "high": 1.09, "higher": 1.18}
STYLE = ("bank", "short")               # all of it with a beep, twice; or only time and temperature, once
PACE = {"slow": .88, "normal": 1.0, "quick": 1.12}
WORDS = "Thank you for calling time and temperature."
_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
         "fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "- - twenty thirty forty fifty sixty seventy eighty ninety".split()


def spell(n):
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")
    return "one hundred" + (" " + spell(n - 100) if n > 100 else "")


def _degrees(n):
    if n < 0:
        return f"{spell(-n)} below zero."
    return f"{spell(n)} degree{'' if n == 1 else 's'}."


def phrases():
    """{clip: what the voice says}"""
    out = {"morning": "Good morning!", "afternoon": "Good afternoon!", "evening": "Good evening!",
           "tone": "At the tone, the time will be", "temp": "The current temperature is", "bye": "Thank you for calling. Goodbye!"}
    out.update({f"h{h:02d}": spell(h) for h in range(1, 13)})
    for half, said in (("AM", "A.M."), ("PM", "P.M.")):
        for m in range(60):
            out[f"m{m:02d}{half}"] = ("o'clock" if not m else f"oh {spell(m)}" if m < 10 else spell(m)) + f" {said}"
    out["s00"] = "exactly."
    out.update({f"s{s:02d}": f"and {spell(s)} seconds." for s in range(STEP, 60, STEP)})
    out.update({f"t{n}": _degrees(n) for n in range(COLDEST, HOTTEST + 1)})
    return out


# ---------------- the line in the record, and its dial plan ----------------

def clean(line, given, words, zone):
    """Adds what a time and temperature line has to `line`. `words` checks a text."""
    code = str(given.get("airport") or "").strip().upper()
    if code and not re.fullmatch(r"[A-Z][A-Z0-9]{3}", code):
        raise ValidationError(f"{code}: an airport's code is 4 letters, like KJFK")
    for key, known in (("pitch", PITCH), ("pace", PACE)):
        line[key] = given.get(key) or "normal"
        if line[key] not in known:
            raise ValidationError(f"unknown {key} {line[key]!r}")
    line["style"] = given.get("style") or "bank"
    if line["style"] not in STYLE:
        raise ValidationError(f"unknown style {line['style']!r}")
    line["voice"], line["own"] = str(given.get("voice") or ""), bool(given.get("own"))
    if not re.fullmatch(r"[a-z0-9_-]{0,30}", line["voice"]):
        raise ValidationError("unknown voice")
    said = " ".join(str(given.get("words", WORDS) or "").split())
    if len(said) > 300 or not re.fullmatch(r"[\w .,'!?&:-]*", said, re.A):
        raise ValidationError("the opening words: up to 300 plain letters, digits and . , ' ! ? & : -")
    line.update(airport=code, words=said, place=words(re.sub(r"[^\w .,'()&/+:-]", " ", str(given.get("place") or "")), "place", 80)
                if code else "", zone=zone(given.get("zone")) if code else "")


def folder(greetings, ext):
    return os.path.join(greetings, f"clock-{ext}")


def steps(line, greetings, zone):
    """What Asterisk does with a call. Raw EPOCH is the server's clock, so NTP decides the beep."""
    at, z = folder(greetings, line["ext"]) + "/", line["zone"] or zone
    degrees = [f"Set(PXD=${{DB(pxtemp/{line['airport']})}})",       # degrees:when
               "GotoIf($[\"${PXD}\"=\"\"]?next)",
               f"GotoIf($[${{EPOCH}}-${{CUT(PXD,:,2)}}>{OLD}]?next)",
               f"Playback({at}temp&{at}t${{CUT(PXD,:,1)}})"] if line["airport"] else []
    words = [f"Playback({at}words)"] if line["words"] else []
    out = ["Answer()", "Wait(1)",
           f"GotoIf($[\"${{STAT(e,{at}ready)}}\"=\"1\"]?go)",       # no clips yet: Asterisk's own voice
           f"SayUnixTime(,{z},IMp)", "Hangup()"]
    if line["style"] == "short":
        said = [*words, f"Set(PXS=${{STRFTIME(${{EPOCH}},{z},%I.%M%p)}})",
                f"Playback({at}h${{CUT(PXS,.,1)}}&{at}m${{CUT(PXS,.,2)}})", *degrees, "(next),Wait(1)", "Hangup()"]
        return out + ["(go)," + said[0], *said[1:]]
    out += [f"(go),Set(PXH=${{STRFTIME(${{EPOCH}},{z},%H)}})",
            f"Playback({at}${{IF($[${{PXH}}<12]?morning:${{IF($[${{PXH}}<18]?afternoon:evening)}})}})"]
    out += [*words, "Set(PXN=0)",
            f"(again),Playback({at}tone)",
            f"Set(PXT=$[${{EPOCH}}+{LEAD}])",
            f"Set(PXT=$[${{PXT}}+({STEP}-(${{PXT}}%{STEP}))%{STEP}])",
            f"Set(PXS=${{STRFTIME(${{PXT}},{z},%I.%M%p.%S)}})",
            f"Playback({at}h${{CUT(PXS,.,1)}}&{at}m${{CUT(PXS,.,2)}}&{at}s${{CUT(PXS,.,3)}})",
            "(wait),GotoIf($[${EPOCH}>=${PXT}]?beep)", "Wait(0.05)", "Goto(wait)",
            f"(beep),Playback({at}beep)", *degrees]
    return out + ["(next),Wait(1)", "Set(PXN=$[${PXN}+1])", "GotoIf($[${PXN}<2]?again)", f"Playback({at}bye)", "Hangup()"]


# ---------------- the weather ----------------

class Weather:
    """Airports looked up before are kept, so going back to one needs no internet."""
    def __init__(self, path):
        self.path = path

    def _get(self, what):
        # a plain name: who runs this is nobody's business there
        req = urllib.request.Request(URL + what, headers={"User-Agent": "Retro-SD-WAN", "Accept": "application/geo+json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read(4_000_000))

    def known(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def station(self, code):
        """-> {"place", "zone"}"""
        code = str(code).strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{3,4}", code):
            raise ValidationError(f"{code or 'nothing'}: an airport's code is 4 letters, like KJFK")
        code = "K" + code if len(code) == 3 else code
        seen = self.known()
        if code in seen:
            return {"airport": code, **seen[code]}
        try:
            p = self._get(code)["properties"]
            got = {"place": str(p["name"])[:80], "zone": str(p["timeZone"])}
        except urllib.error.HTTPError as e:
            raise ValidationError(f"the Weather Service knows no airport {code}" if e.code == 404 else
                                  f"the Weather Service can't be asked now ({e.code}), try again")
        except (OSError, ValueError, KeyError, TypeError):
            raise ValidationError(f"can't look up {code}: no answer from the Weather Service")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w") as f:
            json.dump({**seen, code: got}, f, indent=1)
        os.replace(self.path + ".tmp", self.path)
        return {"airport": code, **got}

    def latest(self, code):
        """-> (degrees Fahrenheit, when). The newest report that has a temperature: some don't."""
        try:
            for x in self._get(code + "/observations?limit=15")["features"]:
                p = x["properties"]
                c = (p.get("temperature") or {}).get("value")
                if c is not None:
                    f = math.floor(c * 9 / 5 + 32.5)
                    if not COLDEST <= f <= HOTTEST:
                        raise ValueError
                    return f, int(datetime.datetime.fromisoformat(p["timestamp"]).timestamp())
        except urllib.error.HTTPError as e:
            raise ValidationError(f"the Weather Service says {e.code}")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ValidationError("no answer from the Weather Service")
        raise ValidationError(f"{code} reports no temperature now")


# ---------------- the voice ----------------

def _shape(data, pitch):
    """A WAV from the voice -> samples at RATE: silence cut, pitch moved, all equally loud."""
    with wave.open(io.BytesIO(data)) as w:
        rate, x = w.getframerate(), array.array("h", w.readframes(w.getnframes()))
    if sys.byteorder == "big":
        x.byteswap()
    loud = [i for i in range(0, len(x), 40) if abs(x[i]) > 350]
    if not loud:
        raise ValidationError("the voice said nothing")
    pad = rate // 50
    x = x[max(0, loud[0] - pad):loud[-1] + pad]
    step = rate * pitch / RATE
    n = int((len(x) - 1) / step)
    x = [x[int(p)] + (x[int(p) + 1] - x[int(p)]) * (p % 1) for p in (i * step for i in range(n))]
    return level(x)


def level(x):
    """All clips equally loud."""
    top = max(map(abs, x)) or 1
    floor = min(350, top * .05)                         # a faint recording is all below 350
    voiced = [v * v for v in x if abs(v) > floor] or [1]
    gain = min(5200 / math.sqrt(sum(voiced) / len(voiced)), 30000 / top)
    return array.array("h", (int(v * gain) for v in x))


def raw(samples):
    if sys.byteorder == "big":
        samples = array.array("h", samples)
        samples.byteswap()
    return samples.tobytes()


def _quiet(secs):
    return array.array("h", bytes(2 * int(RATE * secs)))


def _tone():
    n = int(RATE * .5)
    return array.array("h", (int(9000 * min(1, i / 240, (n - i) / 240) * math.sin(2 * math.pi * 1000 * i / RATE)) for i in range(n)))


_AFTER = {"h": .02, "m": .08, "s": 0, "t": .3}       # seconds of silence behind a clip


def speak(speaker, voice, pitch, pace, texts, put, gentle=False):
    """Have the voice say {name: text}; put(name, samples) as each is ready."""
    exe, model = speaker.model(voice)
    # raising the pitch by playing faster also shortens: the voice makes up for it
    cmd = [exe, "--model", model, "--length_scale", f"{PITCH[pitch] / PACE[pace]:.3f}", "--json-input", "--quiet"]
    if gentle:
        cmd = ["nice", "-n", "19"] + cmd               # calls come first
    work = tempfile.mkdtemp(prefix="voice-")
    try:
        path = {name: os.path.join(work, f"{i}.wav") for i, name in enumerate(texts)}
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            feed = "".join(json.dumps({"text": texts[n], "output_file": path[n]}) + "\n" for n in texts)
            threading.Thread(target=_feed, args=(p.stdin, feed), daemon=True).start()
            back = {v: k for k, v in path.items()}
            for line in p.stdout:                       # it prints each file's name when that's written
                name = back.pop(line.strip(), None)
                if name:
                    with open(path[name], "rb") as f:
                        put(name, _shape(f.read(), PITCH[pitch]))
                    os.remove(path[name])
            if p.wait(30) or back:
                raise ValidationError("the voice stopped halfway")
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            p.stdout.close()
    except OSError as e:
        raise ValidationError(f"the voice didn't work ({e.strerror})")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _feed(pipe, text):
    try:
        with pipe:
            pipe.write(text)
    except OSError:
        pass


def sample(speaker, voice, pitch, pace, words, style="bank", own=None):
    """How a call would sound, as a WAV for the browser. own: the recordings to use, see ownvoice.py"""
    all_, order = phrases(), ["morning", "words", "tone", "h08", "m42AM", "s10", "beep", "temp", "t39"]
    if style == "short":
        order = ["words", "h08", "m42AM", "temp", "t39"]
    got = {"beep": _tone()}
    texts = {n: words if n == "words" else all_[n] for n in order if n != "beep" and (n != "words" or words)}
    for n in own.clips(list(texts), words) if own else ():
        got[n] = own.make(n, words)
        del texts[n]
    if texts:
        speak(speaker, voice, pitch, pace, texts, got.__setitem__)
    out = array.array("h")
    for n in order:
        if n in got:
            out += got[n] + _quiet(_AFTER.get(n[0], .3) if n[1:3].isdigit() else .3)
    return wav(out)


def wav(samples):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(raw(samples))
    return b.getvalue()


# ---------------- keeping it going ----------------

class Clock:
    def __init__(self, pbx, weather):
        self.pbx, self.weather = pbx, weather
        self.temps, self.tried, self.making, self.wrong = {}, {}, {}, {}
        self._kick, self._thread = threading.Event(), None

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="time and temperature", daemon=True)
        self._thread.start()

    def look(self):
        """Something changed: don't wait for the next round."""
        self.tried.clear()
        self._kick.set()

    def _loop(self):
        while True:
            self._kick.clear()
            try:
                self.round()
            except Exception as e:                      # a bad moment mustn't end it
                print(f"[clock] {type(e).__name__}: {e}", flush=True)
            self._kick.wait(30)

    def round(self):
        if not self.pbx.available():
            return
        lines = [l for l in self.pbx.read()["lines"] if l["kind"] == "clock"]
        self._tidy({l["ext"] for l in lines})
        lines = [l for l in lines if not l["off"]]
        for code in {l["airport"] for l in lines if l["airport"]}:
            self._temperature(code)
        for l in lines:
            try:
                self._clips(l)
                self.wrong.pop(l["ext"], None)
            except ValidationError as e:
                self.wrong[l["ext"]] = str(e)
            finally:
                self.making.pop(l["ext"], None)

    def _temperature(self, code):
        if time.time() < self.tried.get(code, 0):
            return
        try:
            f, when = self.weather.latest(code)
            self.temps[code] = {"f": f, "at": when, "error": None}
            self.pbx.ast.run(f"database put pxtemp {code} {f}:{when}")
            self.tried[code] = time.time() + EVERY
        except Exception as e:
            self.temps[code] = {**self.temps.get(code, {"f": None, "at": None}), "error": str(e)}
            self.tried[code] = time.time() + RETRY

    def _tidy(self, keep):
        home = self.pbx.greetings.folder
        for n in os.listdir(home) if os.path.isdir(home) else []:
            m = re.fullmatch(r"clock-(\d{2,6})(\.new|\.old)?", n)
            if m and (m[1] not in keep or m[2]):
                shutil.rmtree(os.path.join(home, n), ignore_errors=True)

    def _clips(self, line):
        """Make them all in a new folder, then swap: until then callers hear the old ones."""
        at = folder(self.pbx.greetings.folder, line["ext"])
        want = {"voice": self.pbx.speaker.pick(line["voice"]), "pitch": line["pitch"], "pace": line["pace"], "phrases": 1}
        try:
            with open(os.path.join(at, "ready")) as f:
                have = json.load(f)
        except (OSError, ValueError):
            have = {}
        same = {k: have.get(k) for k in want} == want
        said = {**phrases(), **({"words": line["words"]} if line["words"] else {})}
        mine, was = self.pbx.own.clips(said, line["words"]) if line.get("own") else {}, have.get("own") or {}
        if same and have.get("words") == line["words"] and mine == was:
            return self._in_time(line, have)
        texts = {n: t for n, t in said.items() if n not in mine and
                 (not same or n in was or n == "words" and have.get("words") != t)}
        new, done = at + ".new", 0
        shutil.rmtree(new, ignore_errors=True)
        if same:
            shutil.copytree(at, new)
            os.remove(os.path.join(new, "ready"))
        else:
            os.mkdir(new)
        os.chmod(new, 0o2750)                           # Asterisk reads it as the folder's group

        def put(name, samples):
            nonlocal done
            with open(os.path.join(new, name + ".sln24"), "wb") as f:
                os.chmod(f.name, 0o640)
                f.write(raw(samples + _quiet(_AFTER.get(name[0], .3) if name[1:3].strip("-").isdigit() else .3)))
            done += 1
            self.making[line["ext"]] = min(99, 100 * done // max(1, len(texts)))
        self.making[line["ext"]] = 0
        try:
            if texts:
                speak(self.pbx.speaker, line["voice"], line["pitch"], line["pace"], texts, put, gentle=True)
            known = {}
            for n in mine:
                if not same or mine[n] != was.get(n):
                    put(n, self.pbx.own.make(n, line["words"], known))
            put("beep", _tone())
            ready = {**want, "words": line["words"], "own": mine, "lead": self._lead(new)}
            with open(os.path.join(new, "ready"), "w") as f:
                os.chmod(f.name, 0o640)
                json.dump(ready, f)
            if os.path.isdir(at):
                os.rename(at, at + ".old")
            os.rename(new, at)
        except OSError as e:
            raise ValidationError(f"can't keep the voice's clips ({e.strerror})")
        finally:
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(at + ".old", ignore_errors=True)
        self._in_time(line, ready)

    @staticmethod
    def _lead(at):
        """How long the slowest hour, minute and seconds take."""
        size = {"h": 0, "m": 0, "s": 0}
        for n in os.listdir(at):
            if re.fullmatch(r"[hms]\d\d([AP]M)?\.sln24", n):
                size[n[0]] = max(size[n[0]], os.path.getsize(os.path.join(at, n)))
        return round(sum(size.values()) / 2 / RATE, 1)

    @staticmethod
    def _in_time(line, ready):
        if line["style"] == "bank" and ready.get("lead", 0) > LEAD:
            raise ValidationError(f"your recordings take up to {ready['lead']} s to say a time and {LEAD} s is all there is, so the beep "
                                  "comes late: say hours, minutes and seconds faster, or pick the short version")

    def status(self, line):
        """For the page: what a caller would hear now."""
        t = self.temps.get(line["airport"]) or {}
        return {"f": t.get("f") if t.get("at") and time.time() - t["at"] < OLD else None, "at": t.get("at"),
                "making": self.making.get(line["ext"]), "error": self.wrong.get(line["ext"]) or t.get("error")}
