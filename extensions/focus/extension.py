"""Focus - Do Not Disturb toggle (code-only tool).

Exposes ONE tool: `dnd`. It toggles macOS Do Not Disturb and, when a duration is
given, schedules an auto-off reminder through the task engine (ctx.inbox_add),
so focus can never be silently left on overnight.

macOS 13+ replaced the old DND checkbox with a Focus mode; Shortcuts is the only
stable public door. We shell out to `shortcuts run` - the user creates a tiny
Shortcut named "Spark Focus On" / "Spark Focus Off" (one Set Focus action each).
If the Shortcut is missing we fall back to the legacy Defaults write and say so
in the result.
"""
import datetime
import subprocess

ON_SHORTCUT = "Spark Focus On"
OFF_SHORTCUT = "Spark Focus Off"


def _run_shortcut(name, timeout=15):
    try:
        p = subprocess.run(["shortcuts", "run", name], capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode == 0, (p.stderr or p.stdout or "").strip()
    except Exception as e:
        return False, type(e).__name__


def _legacy_dnd(on):
    val = "1" if on else "0"
    try:
        subprocess.run(["defaults", "-currentHost", "write",
                        "com.apple.notificationcenterui", "doNotDisturb",
                        "-boolean", val], capture_output=True, timeout=10)
        return True
    except Exception:
        return False


def setup(ctx):
    ctx.log("focus ready")
    cfg = ctx.config or {}
    try:
        default_minutes = int(cfg.get("default_minutes", 60))
    except (TypeError, ValueError):
        default_minutes = 60

    def do_dnd(args, ctx):
        state = (args.get("state") or "on").strip().lower()
        on = state not in ("off", "stop", "disable", "false", "no")
        try:
            minutes = int(float(args.get("minutes") or 0))
        except (TypeError, ValueError):
            minutes = 0

        name = ON_SHORTCUT if on else OFF_SHORTCUT
        ok, msg = _run_shortcut(name)
        method = "shortcut"
        if not ok:
            ok = _legacy_dnd(on)
            method = "legacy-defaults"
            if not ok:
                return {"ok": False,
                        "error": ("could not toggle Focus; create the Shortcuts "
                                  "Spark Focus On / Spark Focus Off first")}

        result = {"on": on, "method": method, "auto_off_at": None}
        if on and minutes > 0:
            end = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
            when = end.strftime("%Y-%m-%d %H:%M")
            speak = "Hey Ethan, focus mode is still on. I turned it off."
            wrote = False
            if hasattr(ctx, "inbox_add"):
                wrote = ctx.inbox_add("turn focus off", when,
                                      speak=speak, priority="medium")
            result["auto_off_at"] = when if wrote else None
            if not wrote:
                result["warning"] = "auto-off reminder could not be scheduled"
        return {"ok": True, "data": result}

    def tools(ctx):
        return [{"name": "dnd",
                 "description": ("Turn Do Not Disturb / Focus on or off. state is "
                                 "on or off; minutes schedules an automatic "
                                 "turn-off after that many minutes (0 = stay on)."),
                 "args": {"state": {"type": "string", "required": False},
                          "minutes": {"type": "number", "required": False}},
                 "fn": do_dnd}]

    return {"tools": tools}
