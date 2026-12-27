"""Sound files of the phone system: menu greetings and voicemail messages.

Everything is an 8 kHz mono 16-bit WAV, which both Asterisk and a browser play. The
browser turns whatever it's given (mp3, a typed text's voice) into that, so nothing
here has to convert audio."""
import base64
import binascii
import io
import os
import re
import shutil
import subprocess
import wave

from router.generate import ValidationError
from router.session import RouterError

MAX_SECS = 180
FOLDERS = ("INBOX", "Old")


def check_wav(data):
    """-> seconds. Anything but the one format we use is refused."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getcomptype()) != (8000, 1, 2, "NONE"):
                raise ValidationError("the sound isn't an 8 kHz mono WAV")
            secs = len(w.readframes(w.getnframes())) / 16000
    except (wave.Error, EOFError):
        raise ValidationError("that isn't a sound file")
    if not 0.3 <= secs <= MAX_SECS:
        raise ValidationError(f"a greeting lasts up to {MAX_SECS} seconds, this one {secs:.1f}")
    return round(secs, 1)


def decode(b64):
    try:
        return base64.b64decode(str(b64 or ""), validate=True)
    except (binascii.Error, ValueError):
        raise ValidationError("that isn't a sound file")


class Greetings:
    def __init__(self, folder):
        self.folder = folder
        self.taken = os.path.join(folder, "recording.wav")      # what a phone is recording now

    def path(self, gid):
        if not re.fullmatch(r"\d{1,6}", str(gid)):
            raise ValidationError("bad greeting")
        return os.path.join(self.folder, f"{gid}.wav")

    def write(self, gid, data):
        check_wav(data)
        path = self.path(gid)
        try:
            with open(path + ".tmp", "wb") as f:
                os.chmod(path + ".tmp", 0o660)
                f.write(data)
            os.replace(path + ".tmp", path)
        except OSError as e:
            raise RouterError(f"can't keep the greeting ({e.strerror}): run deploy/asterisk/install.sh on the server")

    def secs(self, gid):
        try:
            return round(max(0, os.path.getsize(self.path(gid)) - 44) / 16000, 1)
        except OSError:
            return None

    def remove(self, gid):
        try:
            os.remove(self.path(gid))
        except FileNotFoundError:
            pass


class Speaker:
    """Text to speech with piper, all on this machine. Optional: see install.sh."""
    def __init__(self, folder):
        self.exe = os.path.join(folder, "piper", "piper")
        self.voice = os.path.join(folder, "voice.onnx")
        self.more = os.path.join(folder, "voices")      # for the time and temperature line

    def available(self):
        return os.path.exists(self.exe) and os.path.exists(self.voice)

    def voices(self):
        """The names of the extra ones, the first being the usual choice."""
        try:
            have = sorted(n[:-5] for n in os.listdir(self.more) if re.fullmatch(r"[a-z0-9_-]{1,30}\.onnx", n))
        except OSError:
            return []
        return sorted(have, key=lambda n: n != "bryce")

    def pick(self, name):
        """The voice asked for if it's here, else the usual one. "" is the voice of the greetings."""
        have = self.voices()
        return "" if name == "greetings" or not have else name if name in have else have[0]

    def model(self, name):
        if not self.available():
            raise ValidationError("this server has no voice: see deploy/asterisk/voice.sh")
        name = self.pick(name)
        return self.exe, os.path.join(self.more, name + ".onnx") if name else self.voice

    def say(self, words):
        words = " ".join(str(words or "").split())
        if not words or len(words) > 1000:
            raise ValidationError("type what it should say, up to 1000 letters")
        try:
            p = subprocess.run([self.exe, "--model", self.voice, "--sentence_silence", "0.4", "--output_file", "-"],
                               input=words.encode() + b"\n", capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise ValidationError("the voice didn't answer, try a shorter text")
        if p.returncode or p.stdout[:4] != b"RIFF":
            raise ValidationError("the voice couldn't say that")
        return p.stdout


class Mailboxes:
    """Reads what app_voicemail leaves on disk; changes go through Asterisk."""
    def __init__(self, folder, run):
        self.folder, self.run = folder, run

    def _dir(self, box, folder):
        if not re.fullmatch(r"\d{2,6}", str(box)) or folder not in FOLDERS:
            raise ValidationError("bad mailbox")
        return os.path.join(self.folder, str(box), folder)

    def messages(self, box):
        out = []
        for folder in FOLDERS:
            d = self._dir(box, folder)
            try:
                names = sorted(n for n in os.listdir(d) if re.fullmatch(r"msg\d{4}\.txt", n))
            except OSError:
                continue
            for n in names:
                try:
                    with open(os.path.join(d, n), errors="replace") as f:
                        kv = dict(l.strip().split("=", 1) for l in f if "=" in l)
                except OSError:
                    continue
                num = lambda k: int(kv[k]) if kv.get(k, "").isdigit() else 0        # noqa: E731
                out.append({"id": kv.get("msg_id", ""), "folder": folder, "new": folder == "INBOX", "file": n[:-4],
                            "from": kv.get("callerid", "").strip('"') or "unknown", "t": num("origtime"), "secs": num("duration")})
        return sorted(out, key=lambda m: -m["t"])

    def _find(self, box, mid):
        m = next((m for m in self.messages(box) if m["id"] == mid and mid), None)
        if not m or not re.fullmatch(r"[\w-]+", mid):
            raise ValidationError("that message is gone")
        return m

    def audio(self, box, mid):
        m = self._find(box, mid)
        return os.path.join(self._dir(box, m["folder"]), m["file"] + ".wav")

    def remove(self, box, mid):
        said = self.run(f"voicemail remove {box} pbx {self._find(box, mid)['folder']} {mid}")
        if any(m["id"] == mid for m in self.messages(box)):
            raise RouterError(f"the phone system kept the message: {said.strip()[:120]}")

    def heard(self, box, mid):
        if self._find(box, mid)["new"]:
            self.run(f"voicemail move {box} pbx INBOX {mid} Old")

    def moved(self, old, new):
        """The mailbox has another number: its messages come along."""
        a, b = (os.path.dirname(self._dir(x, "INBOX")) for x in (old, new))
        if os.path.isdir(a):
            shutil.rmtree(b, ignore_errors=True)        # what Asterisk made for the new number: empty
            os.rename(a, b)

    def wipe(self, box):
        shutil.rmtree(os.path.dirname(self._dir(box, "INBOX")), ignore_errors=True)

    def forget_pin(self, box):
        """A PIN changed on the phone is kept here and would win over ours."""
        try:
            os.remove(os.path.join(self.folder, str(box), "secret.conf"))
        except FileNotFoundError:
            pass
