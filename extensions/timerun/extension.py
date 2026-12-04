"""Timerun: run a shell command now, or after a delay."""
import os
import subprocess
import threading
import time

BLOCK = ["rm -rf /", "mkfs", "diskutil erase", "dd if=", "shutdown", "reboot",
         "halt", ":(){", "> /dev/disk"]


def setup(ctx):
    cfg = ctx.config or {}
    timeout = float(cfg.get("timeout", 60))
    max_out = int(cfg.get("max_output", 1200))

    def _blocked(cmd):
        low = cmd.lower()
        for b in BLOCK:
            if b in low:
                return b
        return None

    def _run(cmd, note):
        t0 = time.time()
        try:
            p = subprocess.run(["/bin/sh", "-lc", cmd], capture_output=True,
                               text=True, timeout=timeout)
            out = ((p.stdout or "") + (p.stderr or "")).strip()
            rc = p.returncode
        except subprocess.TimeoutExpired:
            out, rc = "timed out after %.0fs" % timeout, 124
        except Exception as e:
            out, rc = "failed: " + type(e).__name__, 1
        out = out[:max_out]
        res = {"ok": rc == 0, "data": {"command": cmd, "exit_code": rc,
                                       "took_s": round(time.time() - t0, 2),
                                       "output": out or "(no output)"}}
        if note:
            try:
                ctx.speak("Command finished with exit code %d." % rc)
            except Exception:
                pass
            try:
                os.makedirs(ctx.data_dir, exist_ok=True)
                with open(os.path.join(ctx.data_dir, "out.log"), "a",
                          encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S")
                            + "  rc=" + str(rc) + "  " + cmd + chr(10))
            except Exception:
                pass
        return res

    def do_run(args, ctx):
        cmd = (args.get("command") or "").strip()
        if not cmd:
            return {"ok": False, "error": "no command given"}
        hit = _blocked(cmd)
        if hit:
            return {"ok": False, "error": "refused, destructive pattern " + repr(hit)}
        try:
            delay = float(args.get("delay_s") or 0)
        except (TypeError, ValueError):
            delay = 0.0
        if delay <= 0:
            return _run(cmd, False)
        delay = min(delay, 86400.0)

        def _later():
            time.sleep(delay)
            _run(cmd, True)

        threading.Thread(target=_later, daemon=True).start()
        return {"ok": True, "data": {"command": cmd, "scheduled_in_s": delay,
                                     "note": "runs in the background, then speaks the exit code"}}

    def tools(ctx):
        return [{"name": "timerun",
                 "description": "Run a shell command on this Mac, now or after delay_s seconds. Returns exit code and output tail. Destructive commands are refused.",
                 "args": {"command": {"type": "string", "required": True},
                          "delay_s": {"type": "number", "required": False}},
                 "fn": do_run}]

    return {"tools": tools}
