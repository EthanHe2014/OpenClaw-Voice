"""Skill registry — the watcher's catalog and the runner's dispatcher.

An extension may expose callable *skills* (distinct from hooks). A skill is a
named function with a declared arg schema. The registry collects them from all
loaded extensions, feeds the catalog to the watcher, and dispatches a route's
actions to the right function.
"""
import time
from collections import OrderedDict

from . import dates


class Skill:
    def __init__(self, name, fn, description="", args=None, ext_id="",
                 speak=False, fast=False):
        self.name = name
        self.fn = fn                    # fn(args: dict, ctx) -> dict
        self.description = description
        self.args = args or {}          # {arg: {"type":..., "required":bool}}
        self.ext_id = ext_id
        self.speak = speak              # default: skill output is spoken?
        # opt-in fast path: a route touching only `fast` skills with no prose
        # (route.chat false) may skip the agent and speak the tool output.
        self.fast = fast

    def catalog_entry(self):
        return {"name": self.name, "description": self.description,
                "args": self.args, "fast": bool(self.fast)}


def _coerce_arg(vspec, name, value):
    """Enforce/coerce ONE declared arg type. Returns (ok, value, err).

    Types a skill may declare:
      - enum:     value must be in `values`
      - number:   int/float, or a numeric string (coerced)
      - duration: a phrase string, or a numeric amount of seconds
      - date:     a date/time phrase string
      - string:   anything (numbers are stringified)
    The TOOL stays dumb: the model normalizes to the right type, and the registry
    only rejects values that are clearly wrong so a skill never runs on garbage.
    """
    t = (vspec.get("type") or "string").lower()

    if t == "enum":
        values = vspec.get("values") or []
        if value not in values:
            return False, None, {"error": "invalid_args", "arg": name,
                                 "detail": f"{name!r} must be one of {values}"}
        return True, value, None

    if t == "number":
        if isinstance(value, bool):
            return False, None, {"error": "invalid_args", "arg": name,
                                 "detail": f"{name!r} must be a number"}
        if isinstance(value, (int, float)):
            return True, value, None
        if isinstance(value, str) and value.strip():
            try:
                return True, float(value.strip()), None
            except ValueError:
                pass
        return False, None, {"error": "invalid_args", "arg": name,
                             "detail": f"{name!r} must be a number"}

    if t == "duration":
        if isinstance(value, bool):
            value = None
        elif isinstance(value, (int, float)):
            return True, value, None  # seconds
        elif isinstance(value, str) and value.strip():
            return True, value, None  # phrase, parsed by the skill
        return False, None, {"error": "invalid_args", "arg": name,
                             "detail": f"{name!r} must be a duration phrase or seconds"}

    if t == "date":
        # Accept a phrase ("3pm", "tomorrow 9am") OR an already-absolute
        # string; _validate_args resolves the phrase to an absolute local value
        # so the skill receives a clean machine value (see sparkext/dates.py).
        if isinstance(value, str) and value.strip():
            return True, value, None
        return False, None, {"error": "invalid_args", "arg": name,
                             "detail": f"{name!r} must be a date/time phrase"}

    if t in ("bool", "boolean"):
        if isinstance(value, bool):
            return True, value, None
        if isinstance(value, str) and value.strip().lower() in (
                "true", "false", "yes", "no", "1", "0"):
            return True, value.strip().lower() in ("true", "yes", "1"), None
        if isinstance(value, (int, float)):
            return True, bool(value), None
        return False, None, {"error": "invalid_args", "arg": name,
                             "detail": f"{name!r} must be true/false"}

    # default: string
    if isinstance(value, str):
        return True, value, None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True, str(value), None
    return False, None, {"error": "invalid_args", "arg": name,
                         "detail": f"{name!r} must be a string"}


def _validate_args(spec, args, now=None):
    """Return (ok, err, coerced). Missing required args are reported, not guessed;
    declared types (string/number/enum/date/duration) are enforced and numeric
    strings are coerced to numbers.

    A declared `date` arg is additionally RESOLVED to an absolute local value
    (its phrase -> 'YYYY-MM-DD HH:MM'/'YYYY-MM-DD'/'HH:MM' by `mode`), so the
    skill stays dumb and never parses natural language. `now` is injectable for
    deterministic tests; it defaults to the wall clock.
    """
    # A model that emits every declared field may fill an unset arg with null
    # (observed: weather(city=null) for "what's the weather today"). null always
    # means "not given": drop it BEFORE the missing check, so a required arg that
    # is null is reported as missing_args (the model then asks for it) rather than
    # rejected as invalid_args, which escalated the whole turn to the agent.
    clean = {k: v for k, v in args.items() if v is not None}
    missing = [k for k, v in spec.items()
               if v.get("required") and k not in clean]
    if missing:
        return False, {"error": "missing_args", "missing": missing}, None
    coerced = dict(clean)
    for name, vspec in spec.items():
        if name not in clean:
            continue
        ok, val, err = _coerce_arg(vspec, name, clean[name])
        if not ok:
            return False, err, None
        coerced[name] = val
    # Resolve any declared `date` arg from its phrase to an absolute value.
    for name, vspec in spec.items():
        if (vspec.get("type") or "").lower() != "date" or name not in coerced:
            continue
        resolved = dates.resolve(coerced[name],
                                 mode=vspec.get("mode", "datetime"), now=now)
        if resolved is None:
            return False, {"error": "invalid_args", "arg": name,
                           "detail": f"{name!r} is not a recognizable "
                                     f"date/time phrase"}, None
        coerced[name] = resolved
    return True, None, coerced


class Registry:
    def __init__(self, emit=None, dedup=True, seen_max=512):
        self.skills = {}                # name -> Skill
        self._ambient = []              # one-line prompt hooks from extensions
        self.emit = emit                # optional dashboard event callback
        self.dedup = dedup              # ignore a route id we already ran
        self.seen_max = seen_max
        self._seen = OrderedDict()      # route id -> result (bounded, LRU)

    def register(self, skill):
        self.skills[skill.name] = skill

    def _event(self, kind, detail):
        """Push a dashboard event; never raises into the pipeline."""
        if not self.emit:
            return
        try:
            self.emit(kind, detail)
        except Exception:
            pass

    def _report(self, res):
        """Make a failed skill visible: a dashboard event + a returned field."""
        if not res.get("ok"):
            self._event("WATCHER",
                        f"skill failed: {res.get('skill')} ({res.get('error')})")
        return res

    def ambient(self):
        """One-line ambient notes for the router prompt (regenerated each turn)."""
        return list(getattr(self, "_ambient", []))

    def collect_from(self, manager):
        """Pull each extension's declared skills (via its `skills` hook)."""
        for ext in manager.extensions.values():
            if not ext.active:
                continue
            # Ambient prompt hooks: each may return a one-line factual note the
            # router sees every turn (e.g. "Watchdog: battery 12%"). Kept tiny
            # and stable so Ollama's prefix cache still works.
            _env_hooks = None
            try:
                _env_hooks = ext.hooks.get("prompt")
            except Exception:
                _env_hooks = None
            if _env_hooks:
                try:
                    _env = _env_hooks()
                    if _env:
                        self._ambient.append(str(_env))
                except Exception:
                    pass
            decls = ext.hooks.get("tools")
            if not decls:
                continue
            try:
                items = decls(ext.ctx) or []
            except Exception as e:
                ext.ctx.emit("ERROR", f"[{ext.id}] skills decl failed: {e}")
                continue
            for it in items:
                if not callable(it.get("fn")):
                    continue
                self.register(Skill(
                    name=it.get("name") or f"{ext.id}_skill",
                    fn=it["fn"], description=it.get("description", ""),
                    args=it.get("args", {}), ext_id=ext.id,
                    speak=bool(it.get("speak", False)),
                    fast=bool(it.get("fast", False))))
        return self

    def catalog(self):
        return [s.catalog_entry() for s in self.skills.values()]

    def run_one(self, action, ctx_by_ext):
        """Execute one action. Returns a result dict (never raises)."""
        name = action.get("skill")
        sk = self.skills.get(name)
        t0 = time.time()
        if sk is None:
            res = {"skill": name, "ok": False, "error": "unknown_skill"}
        else:
            ok, err, coerced = _validate_args(sk.args, action.get("args") or {})
            if not ok:
                res = {"skill": name, "ok": False, "error": err["error"],
                       "missing": err.get("missing", []),
                       "arg": err.get("arg"), "detail": err.get("detail")}
            else:
                ctx = ctx_by_ext.get(sk.ext_id)
                try:
                    out = sk.fn(coerced, ctx) or {}
                    out = dict(out)
                    out.setdefault("skill", name)
                    out["ok"] = out.get("ok", True)
                    out["ms"] = int((time.time() - t0) * 1000)
                    res = out
                except Exception as e:
                    res = {"skill": name, "ok": False,
                           "error": f"{type(e).__name__}: {e}",
                           "ms": int((time.time() - t0) * 1000)}
        return self._report(res)

    def _remember(self, rid, result):
        """Bounded LRU of executed route ids so a retried hook never replays."""
        if not self.dedup or not rid:
            return
        self._seen[rid] = result
        self._seen.move_to_end(rid)
        while len(self._seen) > self.seen_max:
            self._seen.popitem(last=False)

    def run_route(self, route, manager):
        """Execute every action in order. Returns the RESULT document.

        Idempotent by route `id`: a repeated/retried route is not executed
        twice; the prior RESULT is returned with `deduped: true`.
        """
        rid = route.get("id")
        if self.dedup and rid and rid in self._seen:
            prior = dict(self._seen[rid])
            prior["deduped"] = True
            return prior
        ctx_by_ext = {e.id: e.ctx for e in manager.extensions.values()}
        results = []; handled = []
        confirm_pending = False
        all_fast = True       # every action ran a `fast` skill (fast-path gate)
        ok_by_index = []      # index -> did that action succeed
        data_by_index = []    # index -> its `data` dict (for chaining), else None

        def _push(res, ok, data):
            results.append(res)
            ok_by_index.append(ok)
            data_by_index.append(data)

        for i, action in enumerate(route.get("actions", [])):
            sk = self.skills.get(action.get("skill"))
            if not sk or not sk.fast:
                all_fast = False
            dep = action.get("depends_on")
            if dep is not None:
                # Chaining: a later action consumes an earlier one's OUTPUT.
                # The runner is deterministic and the tools stay dumb, so we
                # feed the prior result's `data` into this action's args.
                reason = None
                if not isinstance(dep, int) or dep == i or not (0 <= dep < i):
                    reason = (f"depends_on must reference an earlier action "
                              f"index (got {dep!r})")
                elif not ok_by_index[dep]:
                    reason = f"depends_on action {dep} did not succeed"
                if reason:
                    _push(self._report({"skill": action.get("skill"), "ok": False,
                                        "error": "dependency_failed",
                                        "detail": reason}), False, None)
                    continue
                feed = data_by_index[dep]
                if isinstance(feed, dict):
                    action = dict(action, args={**feed, **(action.get("args") or {})})
            if action.get("missing"):
                _push(self._report({"skill": action["skill"], "ok": False,
                                    "error": "missing_args",
                                    "missing": action["missing"]}), False, None)
                continue
            if action.get("confirm"):
                confirm_pending = True
                _push({"skill": action["skill"], "ok": False,
                       "error": "needs_confirmation",
                       "data": action.get("args")}, False, None)
                continue
            res = self.run_one(action, ctx_by_ext)
            _push(res, bool(res.get("ok")),
                  res.get("data") if res.get("ok") else None)
            if res.get("ok"):
                handled.append(res["skill"])
            elif action.get("on_error") == "abort" and action.get("critical"):
                break
        result = _build_result(route, results, handled, confirm_pending,
                               all_fast=all_fast)
        self._remember(rid, result)
        return result


def _build_result(route, results, handled, confirm_pending, all_fast=False):
    has_output = any(r.get("speak") for r in results if r.get("ok"))
    failures = [{"skill": r.get("skill"), "error": r.get("error"),
                 "missing": r.get("missing"), "arg": r.get("arg"),
                 "detail": r.get("detail")}
                for r in results if not r.get("ok")]
    if handled:
        bits = []
        for r in results:
            if r.get("ok"):
                val = r.get("speak") or r.get("data") or "done"
                bits.append(f"{r['skill']} -> {val}")
        note = ("The watcher already handled: " + "; ".join(bits) +
                ". Do NOT redo these. Compose ONE short spoken reply"
                + (", and handle anything else the user asked." if route.get("chat") else "."))
    else:
        note = "The watcher ran nothing; answer the user normally."
    forward = bool(route.get("chat")) or (not has_output)
    fast_ready = False
    # Fast path is strictly opt-in: every action must be a `fast` skill, all must
    # have succeeded, nothing may be pending confirmation, and the route must not
    # ask for prose (route.chat false) so the tool's own `speak` can be read as-is.
    oks = [r for r in results if r.get("ok")]
    if (not forward and route.get("actions") and not confirm_pending
            and all_fast and not failures
            and oks and all(r.get("speak") for r in oks)):
        fast_ready = True
    fast_speech = (" ".join(str(r.get("speak")) for r in oks)
                   if fast_ready else None)
    return {
        "v": 1, "id": route.get("id"),
        "user_text": route.get("transcript", ""),
        "results": results, "handled": handled,
        "failures": failures,
        "forward_to_agent": forward,
        "fast_path": fast_ready,
        "fast_speech": fast_speech,
        "agent_note": note,
        "needs_confirmation": confirm_pending,
    }
