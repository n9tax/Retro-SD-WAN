"""Accounts for signing in to this web app, kept in data/users.json. Only
salted scrypt hashes are stored. No accounts = no sign-in.

Locked out? On the machine the app runs on, from its folder:

    python -m router.users list
    python -m router.users reset NAME           prints a temporary password
    python -m router.users add NAME [--admin]   likewise
    python -m router.users remove NAME

The running app picks changes up at once; no restart."""
import json
import os
import re
import secrets
import sys
import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

from router.generate import ValidationError

MIN_PASSWORD = 8
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
# easy to read out and type: no 0/o, 1/l/i
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def temp_password():
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(3))


def _clean(name):
    return str(name or "").strip().lower()


class Users:
    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self._nobody = generate_password_hash(secrets.token_hex(8))

    # -- file --

    def _read(self):
        """A missing file means no accounts. A damaged one is an error: it
        must not quietly switch the sign-in off."""
        try:
            with open(self.path) as f:
                return json.load(f)["users"]
        except FileNotFoundError:
            return {}

    def _write(self, users):
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"users": users}, f, indent=2)
        if os.geteuid() == 0:       # run with sudo: the app's account must still read it
            st = os.stat(folder)
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, self.path)

    # -- looking up --

    def any(self):
        return bool(self._read())

    def get(self, name):
        u = self._read().get(_clean(name))
        return {"name": _clean(name), **u} if u else None

    def list(self):
        """Everyone, without the hashes."""
        return [{"name": n, "admin": bool(u.get("admin")),
                 "must_change": bool(u.get("must_change")),
                 "last_login": u.get("last_login")}
                for n, u in sorted(self._read().items())]

    def check(self, name, password):
        """The account if the password is right, else None. An unknown name
        takes as long as a wrong password, so the two can't be told apart."""
        u = self.get(name)
        good = check_password_hash(u["hash"] if u else self._nobody, str(password or ""))
        return u if u and good else None

    # -- changing --

    def _need(self, users, name):
        if _clean(name) not in users:
            raise ValidationError(f"no user {_clean(name)!r}")
        return users[_clean(name)]

    def _keep_an_admin(self, users):
        if not any(u.get("admin") for u in users.values()):
            raise ValidationError("somebody has to be able to manage users: "
                                  "make another user an admin first")

    @staticmethod
    def _hash(password, name):
        password = str(password)
        if len(password) < MIN_PASSWORD:
            raise ValidationError(f"the password needs at least {MIN_PASSWORD} characters")
        if password.lower() == name:
            raise ValidationError("the password can't be the user name")
        return generate_password_hash(password)

    def add(self, name, password=None, admin=False, must_change=True):
        """Returns the password; a temporary one is made up if none is given."""
        name = _clean(name)
        if not _NAME.fullmatch(name):
            raise ValidationError("a user name is letters, digits, dot, dash or "
                                  "underscore, up to 32")
        password = password or temp_password()
        with self._lock:
            users = self._read()
            if name in users:
                raise ValidationError(f"there already is a user {name!r}")
            users[name] = {"hash": self._hash(password, name), "admin": bool(admin),
                           "must_change": bool(must_change), "last_login": None}
            self._keep_an_admin(users)
            self._write(users)
        return password

    def set_password(self, name, password=None, must_change=False):
        password = password or temp_password()
        with self._lock:
            users = self._read()
            u = self._need(users, name)
            u["hash"], u["must_change"] = self._hash(password, _clean(name)), bool(must_change)
            self._write(users)
        return password

    def set_admin(self, name, admin):
        with self._lock:
            users = self._read()
            self._need(users, name)["admin"] = bool(admin)
            self._keep_an_admin(users)
            self._write(users)

    def remove(self, name):
        with self._lock:
            users = self._read()
            self._need(users, name)
            del users[_clean(name)]
            self._keep_an_admin(users)
            self._write(users)

    def signed_in(self, name):
        with self._lock:
            users = self._read()
            self._need(users, name)["last_login"] = int(time.time())
            self._write(users)

    def adopt(self, password):
        """An older version had one shared password and no names: it becomes
        the account "admin"."""
        with self._lock:
            if not self._read():
                self._write({"admin": {"hash": generate_password_hash(password), "admin": True,
                                       "must_change": False, "last_login": None}})


def main(argv):
    home = os.environ.get("RETRO_SDWAN_HOME") or \
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    users = Users(os.path.join(home, "data", "users.json"))
    words = [a for a in argv if not a.startswith("-")]
    try:
        if words == ["list"]:
            for u in users.list():
                seen = time.strftime("%Y-%m-%d %H:%M", time.localtime(u["last_login"])) \
                    if u["last_login"] else "never"
                print(f"{u['name']:<20} {'admin' if u['admin'] else '':<6} last sign-in {seen}"
                      + ("  (temporary password)" if u["must_change"] else ""))
        elif len(words) == 2 and words[0] == "reset":
            print("temporary password:", users.set_password(words[1], must_change=True))
        elif len(words) == 2 and words[0] == "add":
            admin = "--admin" in argv or not users.any()
            print("temporary password:", users.add(words[1], admin=admin))
        elif len(words) == 2 and words[0] == "remove":
            users.remove(words[1])
            print("removed", words[1])
        else:
            print(__doc__)
            return 2
    except ValidationError as e:
        print("error:", e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
