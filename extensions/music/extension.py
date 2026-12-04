"""Music — pure tool extension.

Exposes ONE tool: `music`. It runs the host helpers (`~/bin/ncplay`,
`~/bin/ncduck`) and returns RESULT DATA. It does NOT speak and does NOT consume
the turn — OpenClaw phrases the reply (TTS reads that).

The MODEL is the interpreter: it fills `command` (play/stop/volume), `target`
(whatever the user actually named — a song, artist, playlist, or mood), and for
volume a numeric `level`. This tool stays dumb.

What it does NOT do is invent a success. `ncplay` resolves free text through
NetEase search and blocks until mpv confirms a real track, so `ok: true` here
means audio is genuinely playing, and `data.title` is the actual track title.
A failed resolve comes back as `ok: false` with the reason.
"""
import json
import os
import re
import subprocess

PLAY = os.path.expanduser("~/bin/ncplay")
DUCK = os.path.expanduser("~/bin/ncduck")

# Cold start: yt-dlp has to hit NetEase and resolve the playlist before mpv
# reports a title. Typical is 2-4s; the cap keeps a bad network from holding a
# voice turn hostage - we fail fast and say so instead of hanging.
PLAY_WAIT = 15
PLAY_TIMEOUT = 30


def _run(cmd, timeout=15, extra_env=None):
    env = dict(os.environ)
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    if extra_env:
        env.update(extra_env)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def _status():
    """What is ACTUALLY playing, straight from mpv's IPC socket."""
    code, out, _ = _run([PLAY, "status"], timeout=8)
    if code != 0 or not out:
        return {}
    try:
        return json.loads(out)
    except Exception:
        return {}


def setup(ctx):
    ctx.log("music ready")
    cfg = ctx.config or {}

    def do_music(args, ctx):
        cmd = (args.get("command") or "").strip().lower()
        target = (args.get("target") or "").strip()
        if not cmd:
            cmd = "play"
            ctx.log("music: no command given, defaulting to play")
        if cmd in ("play", "resume", "start"):
            # The router fills target with the words it heard ("like playlist",
            # "my liked songs"). ncsearch then matches a *different* public
            # playlist of that name and plays that. Collapse any phrase that is
            # really "my liked songs" to the ncplay trigger.
            low = re.sub(r"[^a-z ]", "", target.lower())
            low = " ".join(w for w in low.split() if w not in ("my", "the", "some", "a"))
            if low in ("liked", "like", "favorite", "favorites", "favourite",
                       "favourites", "liked songs", "like songs", "liked playlist",
                       "like playlist", "liked music", "like music", "playlist",
                       "songs", "music", "") or low.startswith("liked") \
                    or low.startswith("like playlist") or low.startswith("like song"):
                if target:
                    ctx.log(f"music: treating {target!r} as the liked playlist")
                target = "liked"

        if cmd in ("play", "resume", "start"):
            # No target: the user said only "play some music". Default to their
            # liked playlist instead of bouncing a question back.
            arg = target or "liked"
            code, out, err = _run([PLAY, arg], timeout=PLAY_TIMEOUT,
                                  extra_env={"NCPLAY_WAIT": str(PLAY_WAIT)})

            if code != 0:
                return {"ok": False,
                        "error": err or out or "could not start playback",
                        "data": {"action": "play", "target": arg,
                                 "started": False}}

            # ncplay reports what it actually did: the confirmed track title, plus
            # whether it is a single song or a playlist and which playlist.
            fields = {}
            for line in out.splitlines():
                k, _, v = line.partition(":")
                if k.strip() in ("playing", "kind", "pick"):
                    fields[k.strip()] = v.strip()
            title = fields.get("playing", "")
            kind = fields.get("kind", "song")
            pick = fields.get("pick", "")

            # The spoken line is decided HERE because only this side knows the
            # difference between one track and a whole playlist. Saying "playing
            # <one title>" for a 350-track playlist is what made the reply wrong.
            if kind == "playlist":
                label = pick or "your playlist"
                speak = f"{label} is on, starting with {title}."
            elif title:
                speak = f"Playing {title}."
            else:
                speak = "Music is on."

            return {"ok": True, "speak": speak, "data": {
                "action": "play",
                "requested": target or "liked songs",
                "kind": kind,
                "playlist": pick or None,
                "title": title,
                "playing": True}}

        if cmd in ("stop", "halt", "pause", "kill"):
            _run([PLAY, "stop"])
            return {"ok": True, "data": {"action": "stop", "playing": False}}

        if cmd in ("status", "now_playing", "what"):
            st = _status()
            if st.get("playing"):
                return {"ok": True, "data": {
                    "action": "status", "title": st.get("title"),
                    "playing": True}}
            return {"ok": True, "data": {"action": "status", "title": None,
                                         "playing": False}}

        if cmd in ("volume", "set_volume"):
            v = args.get("level")
            if v is None:
                return {"ok": False, "error": "volume needs a numeric level 0-100"}
            v = max(0, min(100, int(float(v))))
            code, _, _ = _run([DUCK, str(v)])
            return {"ok": code == 0, "data": {"action": "volume", "level": v}}

        return {"ok": False, "error": f"unknown music command: {cmd!r}"}

    def tools(ctx):
        return [{
            "name": "music",
            "description": ("Control NetEase music. command='play' with target = "
                            "what the user named (song, artist, playlist, or mood "
                            "like 'soft sleeping music'); omit target when they "
                            "named nothing. 'stop' (also pause); 'status' to check "
                            "what is really playing; 'volume' with level 0-100."),
            "args": {
                "command": {"type": "enum", "required": True,
                            "values": ["play", "stop", "status", "volume"]},
                "target": {"type": "string", "required": False,
                           "description": ("what to play, in the user's own words "
                                           "- a song, artist, playlist or mood; "
                                           "omit when they named nothing")},
                "level": {"type": "number", "required": False,
                          "description": ("0-100: up/louder->80, down/quieter->40, "
                                          "max->100, mute->0")},
            },
            "fn": do_music,
            "fast": True,
        }]

    return {"tools": tools}
