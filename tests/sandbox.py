"""Import this before `app`: it points the program at an empty temporary
folder, so a test can never read the real config.json (and dial the real
routers) or write to the real billing database."""
import atexit
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
HOME = tempfile.mkdtemp(prefix="retro-sdwan-test-")
os.environ["RETRO_SDWAN_HOME"] = HOME
os.makedirs(os.path.join(HOME, "data"))
atexit.register(shutil.rmtree, HOME, ignore_errors=True)


def config(settings):
    """Write HOME/config.json and return its path."""
    path = os.path.join(HOME, "config.json")
    with open(path, "w") as f:
        json.dump(settings, f)
    return path


config({"devices": []})
