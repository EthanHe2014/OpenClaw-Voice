#!/usr/bin/env python3
"""Smoke test for the music extension's host contract.

Run: ./.venv/bin/python _smoke_music.py [--live]

Default (no --live) only checks the resolver + registry wiring without making
noise: it asserts ncsearch maps mood words to PLAYLISTS and named songs to
SONGS, and that the tool declares the commands we actually support.

--live additionally plays one track and asserts ncplay reports a real title,
then stops. Use it when you want proof audio works end to end.
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from sparkext import Manager

HOME = os.path.expanduser("~")
NCPLAY = os.path.join(HOME, "bin", "ncplay")
NCSEARCH = os.path.join(HOME, "bin", "ncsearch")

fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (("  " + detail) if detail else ""))
    if not cond:
        fails.append(name)


def resolve(text):
    r = subprocess.run([NCSEARCH, text], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return None, None
    url, _, label = r.stdout.strip().partition("|")
    return url, label


def test_resolver():
    print("\n-- ncsearch resolves free text --")
    url, label = resolve("soft music")
    check("mood 'soft music' -> playlist", bool(url) and "/playlist?id=" in url, label or "")
    url, label = resolve("soft sleeping music")
    check("mood 'soft sleeping music' -> playlist",
          bool(url) and "/playlist?id=" in url, label or "")
    url, label = resolve("菊次郎的夏天")
    check("named song -> song URL", bool(url) and "/song?id=" in url, label or "")
    url, label = resolve("Play")
    check("named song 'Play' -> song URL", bool(url) and "/song?id=" in url, label or "")


def test_tool_schema():
    print("\n-- tool schema --")
    mgr = Manager(root=os.path.join(ROOT, "extensions"),
                  data_root=tempfile.mkdtemp(prefix="sparkext_music_"),
                  host={"emit": lambda k, d: None, "speak": lambda t: None},
                  emit=lambda k, d: None)
    mgr.load_all(force=True)
    ext = mgr.extensions.get("music")
    check("music extension loaded", ext is not None)
    if not ext:
        return

    tools = ext.hooks["tools"](ext.ctx)
    tool = tools[0]
    values = tool["args"]["command"]["values"]
    check("play/stop/volume/status declared",
          all(v in values for v in ("play", "stop", "volume", "status")), str(values))
    check("target is free text (no enum)", tool["args"]["target"].get("type") != "enum")

    fn = tool["fn"]
    bad = fn({"command": "volume"}, ext.ctx)
    check("volume without level fails cleanly", bad.get("ok") is False, str(bad.get("error")))
    unknown = fn({"command": "nonsense"}, ext.ctx)
    check("unknown command fails cleanly", unknown.get("ok") is False)


def test_live():
    print("\n-- live playback --")
    r = subprocess.run([NCPLAY, "soft music"], capture_output=True, text=True, timeout=120)
    check("ncplay exits 0", r.returncode == 0,
          (r.stdout + r.stderr).strip().splitlines()[-1] if (r.stdout + r.stderr).strip() else "")
    check("ncplay names a real track", r.stdout.strip().startswith("playing: "), r.stdout.strip())

    st = subprocess.run([NCPLAY, "status"], capture_output=True, text=True, timeout=15)
    try:
        data = json.loads(st.stdout)
    except Exception:
        data = {}
    check("status says playing", data.get("playing") is True, str(data))

    # A name that resolves to nothing must fail loudly, not silently.
    bad = subprocess.run([NCPLAY, "zzzqqqxxxyyy not a song"], capture_output=True,
                         text=True, timeout=60)
    check("unresolvable name exits non-zero", bad.returncode != 0, str(bad.returncode))

    subprocess.run([NCPLAY, "stop"], capture_output=True, text=True, timeout=20)
    st = subprocess.run([NCPLAY, "status"], capture_output=True, text=True, timeout=15)
    try:
        data = json.loads(st.stdout)
    except Exception:
        data = {}
    check("stop really stops", data.get("playing") is not True, str(data))


def main():
    test_resolver()
    test_tool_schema()
    if "--live" in sys.argv:
        test_live()

    print("\n%d failure(s)" % len(fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
