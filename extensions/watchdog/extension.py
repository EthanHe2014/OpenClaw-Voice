"""Watchdog — ambient code-based conditions. Zero model calls.

The watcher announces the signals in its PROMPT on every turn ("Watchdog:
battery 12% and falling..."), so the local model answers "how much battery do I
have" without a tool call and the dashboard keeps the numbers visible. The tool
`health` reads the same snapshot on demand.

All checks are cheap shell reads, cached for `cache_s` seconds so a burst of
calls never hammers the machine.
"""
import subprocess
import time


def _sh(cmd, timeout=2.0):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def setup(ctx):
    cfg = ctx.config or {}
    try:
        low = int(cfg.get("battery_low", 20))
        hot = float(cfg.get("cpu_hot", 85))
        full = int(cfg.get("disk_full", 90))
        cache_s = float(cfg.get("cache_s", 10))
    except (TypeError, ValueError):
        low, hot, full, cache_s = 20, 85.0, 90, 10.0

    def _battery():
        out = _sh(["pmset", "-g", "batt"]).strip()
        pct, charging = None, None
        for tok in out.replace(";", " ").split():
            if tok.endswith("%"):
                try: pct = int(tok.rstrip("%"))
                except ValueError: pass
        if "AC Power" in out: charging = True
        elif "Battery Power" in out: charging = False
        return pct, charging

    def _disk():
        out = _sh(["df", "-k", "/"]).splitlines()
        if len(out) < 2: return None
        f = out[1].split()
        try:
            used, avail = int(f[2]), int(f[3])
        except (IndexError, ValueError):
            return None
        total = used + avail
        return round(100.0 * used / total) if total else None

    def _cpu():
        out = _sh(["ps", "-A", "-o", "%cpu"]).splitlines()[1:]
        total = 0.0
        for line in out:
            try: total += float(line.strip())
            except ValueError: pass
        return round(total, 1)

    def snapshot():
        hit = ctx.get_state("snap")
        if hit and time.time() - hit.get("t", 0) < cache_s:
            return hit
        pct, charging = _battery()
        snap = {"t": time.time(), "battery_pct": pct, "charging": charging,
                "disk_pct": _disk(), "cpu_pct": _cpu()}
        ctx.set_state("snap", snap)
        return snap

    def conditions():
        s = snapshot()
        c = []
        if s.get("battery_pct") is not None and str(s.get("charging")) != "True" \
                and s["battery_pct"] <= low:
            c.append("battery %d%% and not charging" % s["battery_pct"])
        if s.get("disk_pct") is not None and s["disk_pct"] >= full:
            c.append("disk %d%% full" % s["disk_pct"])
        if s.get("cpu_pct") is not None and s["cpu_pct"] >= hot:
            c.append("CPU load %.0f%%" % s["cpu_pct"])
        return c

    def do_health(args, ctx):
        s = snapshot()
        return {"ok": True, "data": {"battery_pct": s.get("battery_pct"),
                                     "charging": s.get("charging"),
                                     "disk_pct": s.get("disk_pct"),
                                     "cpu_pct": s.get("cpu_pct"),
                                     "warnings": conditions(),
                                     "source": "watchdog (pmset/df/ps)"}}

    def tools(ctx):
        return [{"name": "health",
                 "description": ("Read machine health: battery percent and whether it is "
                                 "charging, disk usage, total CPU load, and any active "
                                 "warnings (low battery, nearly full disk, high load)."),
                 "args": {},
                 "fn": do_health}]

    def prompt(ctx):
        try:
            c = conditions()
        except Exception:
            return ""
        if not c:
            return ""
        return "Watchdog: " + "; ".join(c) + "."

    return {"tools": tools, "prompt": prompt}
