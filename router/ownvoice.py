"""Your own voice on the time and temperature line.

You record some forty pieces ("forty", "two", "A.M."); the clips timetemp.py needs
("forty-two A.M.") are joined from them. A clip with a piece missing keeps the computer's
voice, so half a set works too.

The recording of the opening words belongs to their text: other words, another recording.
Files are raw samples at timetemp.RATE in data/clockvoice/. The browser turns whatever it
is given into a WAV at that rate. No Flask in here."""
import array
import hashlib
import io
import os
import re
import sys
import wave

from router import timetemp
from router.generate import ValidationError

RATE = timetemp.RATE
LONGEST, READING = 20, 900              # seconds: one piece, the whole list in one go
PAD, JOIN = RATE // 40, RATE // 25      # kept around a piece, quiet between two of them
_LAST = ["hundred", "oh", "oclock", "am", "pm", "degrees", "degree", "below"]
_LONG = ["morning", "afternoon", "evening", "tone", "and", "seconds", "exactly", "bye"]      # only the long version says these
_P = timetemp.phrases()
SAY = {"temp": _P["temp"], **{f"n{n}": timetemp.spell(n) for n in [*range(20), *range(20, 100, 10)]},
       "hundred": "one hundred", "oh": "oh", "oclock": "o'clock", "am": "A.M.", "pm": "P.M.", "degrees": "degrees",
       "degree": "degree", "below": "below zero", "morning": _P["morning"], "afternoon": _P["afternoon"], "evening": _P["evening"],
       "tone": _P["tone"], "and": "and", "seconds": "seconds", "exactly": "exactly", "bye": _P["bye"]}
_ALSO = {"words": ["opening", "openingwords"], "temp": ["temperature"], "hundred": ["100", "hundred"], "oh": ["oh", "o"],
         "below": ["belowzero", "minus"], "tone": ["atthetone"], "bye": ["goodbye"]}


def pieces(style, words=""):
    """What to record, in the order to read it."""
    ids = (["words"] if words else []) + ["temp"] + [f"n{n}" for n in [*range(20), *range(20, 100, 10)]] + _LAST
    return ids + (_LONG if style != "short" else [])


def names(pid, words=""):
    """The file names (small letters and digits only) that mean this piece."""
    plain = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())      # noqa: E731
    return sorted({pid, plain(words if pid == "words" else SAY[pid]), *([pid[1:]] if re.fullmatch(r"n\d+", pid) else []), *_ALSO.get(pid, [])} - {""})


def _number(n):
    if n >= 100:
        return ["hundred"] + (_number(n - 100) if n > 100 else [])
    return [f"n{n}"] if n < 20 or not n % 10 else [f"n{n // 10 * 10}", f"n{n % 10}"]


def parts(clip):
    """The pieces of one of timetemp's clips."""
    if m := re.fullmatch(r"h(\d\d)", clip):
        return _number(int(m[1]))
    if m := re.fullmatch(r"m(\d\d)([AP]M)", clip):
        n = int(m[1])
        return (["oclock"] if not n else ["oh", f"n{n}"] if n < 10 else _number(n)) + [m[2].lower()]
    if m := re.fullmatch(r"s(\d\d)", clip):
        return ["and", *_number(int(m[1])), "seconds"] if int(m[1]) else ["exactly"]
    if m := re.fullmatch(r"t(-?\d+)", clip):
        n = int(m[1])
        return _number(abs(n)) + ["below" if n < 0 else "degree" if n == 1 else "degrees"]
    return [clip]


# ---------------- finding the voice in a recording ----------------

def _read(data, most):
    try:
        with wave.open(io.BytesIO(data)) as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getcomptype()) != (RATE, 1, 2, "NONE"):
                raise ValidationError(f"the sound isn't a {RATE // 1000} kHz mono WAV")
            x = array.array("h", w.readframes(w.getnframes()))
    except (wave.Error, EOFError, ValueError) as e:
        if isinstance(e, ValidationError):
            raise
        raise ValidationError("that isn't a sound file")
    if sys.byteorder == "big":
        x.byteswap()
    if len(x) > most * RATE:
        raise ValidationError(f"that's {len(x) // RATE} seconds long; up to {most} is fine")
    return x


def _spans(x):
    """[start, end] in samples of everything that isn't quiet, clicks left out. The room's own noise counts as quiet."""
    step = RATE // 100
    peaks = [max(max(w), -min(w)) for w in (x[i:i + step] for i in range(0, len(x), step))]
    top = max(peaks, default=0)
    if top < 200:
        raise ValidationError("there is nothing to hear in that recording")
    noise = sorted(peaks)[len(peaks) // 10]
    loud, out = max(120, top * .04, min(noise * 2.5, top * .15)), []
    for i, p in enumerate(peaks):
        if p > loud:
            if out and i - out[-1][1] <= 8:
                out[-1][1] = i + 1
            else:
                out.append([i, i + 1])
    kept = [s for s in out if s[1] - s[0] >= 5] or out
    return [[a * step, min(len(x), b * step)] for a, b in kept]


def _cut(x, a, b):
    """One piece out of a recording: a little room around it, no clicks at the ends, as loud as the others."""
    a, b = max(0, a - PAD), min(len(x), b + PAD)
    if b - a > LONGEST * RATE:
        raise ValidationError(f"one piece lasts up to {LONGEST} seconds")
    x, fade = timetemp.level(x[a:b]), RATE // 200
    for i in range(min(fade, len(x) // 2)):
        x[i] = int(x[i] * i / fade)
        x[-1 - i] = int(x[-1 - i] * i / fade)
    return x


def split(x, count):
    """A list read in one go -> its `count` pieces, cut at the longest silences."""
    s = _spans(x)
    gaps = sorted(((b[0] - a[1], i + 1) for i, (a, b) in enumerate(zip(s, s[1:]))), reverse=True)
    if count > 1:
        clear = len(gaps) >= count - 1 and gaps[count - 2][0] >= .3 * RATE and (len(gaps) < count or gaps[count - 2][0] >= 1.3 * gaps[count - 1][0])
        if not clear:
            heard = 1 + sum(g >= .5 * RATE for g, _ in gaps)
            raise ValidationError(f"the list has {count} pieces, and I hear {heard}. Read them all in order, with a good second of quiet between two")
    cuts = [0, *sorted(i for _, i in gaps[:count - 1]), len(s)]
    return [_cut(x, s[a][0], s[b - 1][1]) for a, b in zip(cuts, cuts[1:])]


class Own:
    def __init__(self, folder):
        self.folder = folder

    def _path(self, pid, words=""):
        if pid == "words":
            if not words:
                raise ValidationError("type the opening words first")
            return os.path.join(self.folder, f"words-{hashlib.sha256(words.encode()).hexdigest()[:16]}.raw")
        if pid not in SAY:
            raise ValidationError("there is no such piece")
        return os.path.join(self.folder, pid + ".raw")

    def _keep(self, pid, words, x):
        path = self._path(pid, words)
        os.makedirs(self.folder, exist_ok=True)
        with open(path + ".tmp", "wb") as f:
            f.write(timetemp.raw(x))
        os.replace(path + ".tmp", path)

    def put(self, pid, words, data):
        self._path(pid, words)
        x = _read(data, 4 * LONGEST)
        s = _spans(x)
        self._keep(pid, words, _cut(x, s[0][0], s[-1][1]))

    def put_all(self, style, words, data):
        """The whole list in one recording. Nothing is kept unless all of it was understood."""
        ids = pieces(style, words)
        for pid, x in zip(ids, split(_read(data, READING), len(ids))):
            self._keep(pid, words, x)
        return len(ids)

    def remove(self, pid, words=""):
        try:
            os.remove(self._path(pid, words))
        except FileNotFoundError:
            pass

    def secs(self, pid, words=""):
        try:
            return round(os.path.getsize(self._path(pid, words)) / 2 / RATE, 1)
        except (OSError, ValidationError):
            return None

    def get(self, pid, words=""):
        x = array.array("h")
        try:
            with open(self._path(pid, words), "rb") as f:
                x.frombytes(f.read())
        except FileNotFoundError:
            raise ValidationError("that piece isn't recorded")
        if sys.byteorder == "big":
            x.byteswap()
        return x

    def clips(self, wanted, words=""):
        """Which of these clips can be made -> {clip: a mark that changes with its recordings}"""
        seen, out = {}, {}
        for clip in wanted:
            marks = []
            for pid in parts(clip):
                if pid not in seen:
                    try:
                        seen[pid] = str(os.stat(self._path(pid, words)).st_mtime_ns)
                    except (OSError, ValidationError):
                        seen[pid] = None
                marks.append(seen[pid])
            if all(marks):
                out[clip] = "-".join(marks)
        return out

    def make(self, clip, words="", known=None):
        """known: a dict that keeps the pieces between calls"""
        known, out = {} if known is None else known, array.array("h")
        for pid in parts(clip):
            if pid not in known:
                known[pid] = self.get(pid, words)
            if out:
                out += array.array("h", bytes(2 * JOIN))
            out += known[pid]
        return out
