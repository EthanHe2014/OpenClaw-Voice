"""Unit tests for the bridge: transcript -> route -> result -> agent handoff.

Uses fake watcher/registry objects so no model or pipeline is touched.
"""
import json
import os

from sparkext.bridge import Bridge, format_for_agent


class _FakeWatcher:
    def __init__(self, route):
        self._route = route
        self.calls = []

    def route(self, transcript, skills, history=None):
        self.calls.append((transcript, history))
        return dict(self._route)


class _FakeRegistry:
    def __init__(self, result):
        self._result = result
        self.ran = False

    def catalog(self):
        return []

    def run_route(self, route, manager):
        self.ran = True
        return self._result


class _Mgr:
    extensions = {}


def test_chat_passthrough_skips_registry():
    route = {"intent": "chat", "actions": [], "transcript": "tell me a joke"}
    reg = _FakeRegistry({"handled": []})
    b = Bridge(_Mgr(), reg, _FakeWatcher(route))
    text, result, r = b.process("tell me a joke")
    assert text == "tell me a joke"
    assert reg.ran is False


def test_skill_route_runs_and_formats():
    route = {"intent": "skill", "actions": [{"skill": "calculator"}],
             "transcript": "what's 47 times 89", "chat": True}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True, "speak": "4183",
                           "data": {"value": 4183}}],
              "failures": []}
    reg = _FakeRegistry(result)
    b = Bridge(_Mgr(), reg, _FakeWatcher(route))
    text, res, r = b.process("what's 47 times 89")
    assert reg.ran is True
    assert "4183" in text
    assert "Do NOT call this tool again" in text


def test_route_is_logged(tmp_path):
    log = tmp_path / "routes.jsonl"
    route = {"intent": "skill", "actions": [{"skill": "calculator"}],
             "transcript": "1+1", "confidence": 1.0, "notes": ""}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True, "speak": "2"}],
              "failures": []}
    b = Bridge(_Mgr(), _FakeRegistry(result), _FakeWatcher(route),
               log_path=str(log))
    b.process("1+1")
    line = json.loads(log.read_text().splitlines()[0])
    assert line["handled"] == ["calculator"]
    assert line["actions"] == ["calculator"]


def test_format_for_agent_plain_when_nothing_happened():
    assert format_for_agent("hi there", {"handled": [], "results": [],
                                         "failures": []}) == "hi there"


def test_format_for_agent_lists_failures():
    result = {"handled": [], "results": [],
              "failures": [{"skill": "weather", "error": "skill_error"}]}
    out = format_for_agent("what's the weather", result)
    assert "FAILED" in out and "weather" in out


def test_format_for_agent_confirmation_prompt():
    result = {"handled": [], "results": [],
              "failures": [{"skill": "danger", "error": "needs_confirmation"}],
              "needs_confirmation": True}
    out = format_for_agent("delete it", result)
    assert "confirmation" in out
    # needs_confirmation itself is not reported as a hard failure
    assert "FAILED" not in out


def test_format_for_agent_dict_output_is_json():
    result = {"handled": ["stats"],
              "results": [{"skill": "stats", "ok": True, "speak": None,
                           "data": {"battery": 80}}],
              "failures": []}
    out = format_for_agent("battery", result)
    assert '"battery": 80' in out


# --- confirm gate -----------------------------------------------------------
#
# The gate is resolved by the MODEL now (`watcher.classify_reply`), not by word
# lists, so these tests drive a fake classifier instead of feeding it keywords.

def test_gate_uses_the_model_classifier_not_keywords():
    """'stop the music' is a command: the gate must not read it as a decline."""
    blocked = {"intent": "skill", "transcript": "delete everything",
               "actions": [{"skill": "danger", "args": {}, "confirm": True}]}
    music = {"intent": "skill", "transcript": "stop the music",
             "chat": False, "answer": True,
             "actions": [{"skill": "calculator", "args": {"expr": "1"}}]}

    class _GateReg:
        def catalog(self):
            return []

        def run_route(self, route, manager):
            if route["actions"][0].get("confirm"):
                return {"handled": [], "results": [], "failures": [],
                        "needs_confirmation": True}
            return {"handled": ["calculator"], "results": [], "failures": []}

    w = _FakeWatcherSeq([blocked, music])
    w.classify_reply = lambda text, desc="": "unrelated"   # a new command
    b = Bridge(_Mgr(), _GateReg(), w)
    b.process("delete everything")          # blocks, remembers the pending route
    assert b._pending is not None
    b.process("stop the music")
    assert b._pending is None               # dropped, command proceeded
    assert len(w.calls) == 2                # the router DID see the command


def test_gate_yes_runs_the_blocked_action():
    blocked = {"intent": "skill", "transcript": "rm the file",
               "actions": [{"skill": "danger", "args": {}, "confirm": True}]}

    class _GateReg:
        def catalog(self):
            return []

        def run_route(self, route, manager):
            if route["actions"][0].get("confirm"):
                return {"handled": [], "results": [], "failures": [],
                        "needs_confirmation": True}
            return {"handled": ["danger"], "results": [], "failures": []}

    w = _FakeWatcherSeq([blocked])
    w.classify_reply = lambda text, desc="": "yes"
    b = Bridge(_Mgr(), _GateReg(), w)
    b.process("rm the file")
    assert b._pending is not None
    _, res, _ = b.process("yeah go on then")
    assert b._pending is None
    assert res.get("handled") == ["danger"]


def test_gate_without_a_classifier_never_runs_the_action():
    """No model available -> drop the pending route, never auto-approve."""
    blocked = {"intent": "skill", "transcript": "rm the file",
               "actions": [{"skill": "danger", "args": {}, "confirm": True}]}

    class _GateReg:
        def catalog(self):
            return []

        def run_route(self, route, manager):
            return {"handled": [], "results": [], "failures": [],
                    "needs_confirmation": True}

    w = _FakeWatcherSeq([blocked, {"intent": "chat", "actions": []}])
    b = Bridge(_Mgr(), _GateReg(), w)      # _FakeWatcherSeq has no classifier
    b.process("rm the file")
    assert b._pending is not None
    b.process("hmm")
    assert b._pending is None              # dropped, not executed


class _FakeWatcherSeq:
    """Returns queued routes in order, so one test can drive two utterances."""
    def __init__(self, routes):
        self._routes = list(routes)
        self.calls = []

    def route(self, transcript, skills, history=None):
        self.calls.append(transcript)
        return dict(self._routes.pop(0) if self._routes else
                    {"intent": "chat", "actions": [], "transcript": transcript})


class _ConfirmRegistry:
    """Emulates run_route's confirm gate: never runs a confirm:true action."""
    def __init__(self):
        self.ran = []

    def catalog(self):
        return []

    def run_route(self, route, manager):
        results = []
        handled = []
        needs = False
        for a in route.get("actions", []):
            if a.get("confirm"):
                needs = True
                results.append({"skill": a["skill"], "ok": False,
                                "error": "needs_confirmation"})
                continue
            self.ran.append(a["skill"])
            handled.append(a["skill"])
            results.append({"skill": a["skill"], "ok": True, "speak": "done"})
        return {"handled": handled, "results": results, "failures": [],
                "needs_confirmation": needs, "forward_to_agent": True}


def test_confirm_blocks_then_yes_runs_the_action():
    route = {"id": "r-c1", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True}],
             "transcript": "delete everything", "chat": True}
    reg = _ConfirmRegistry()
    w = _FakeWatcherSeq([route])
    w.classify_reply = lambda text, desc="": "yes"     # the model said yes
    b = Bridge(_Mgr(), reg, w)

    text, res, _ = b.process("delete everything")
    assert reg.ran == []                       # nothing ran on the first turn
    assert res["needs_confirmation"] is True
    assert "confirmation" in text.lower()
    assert b._pending is not None

    text2, res2, _ = b.process("yes")
    assert reg.ran == ["danger"]               # ran only after the yes
    assert res2["handled"] == ["danger"]
    assert b._pending is None


def test_confirm_no_drops_the_action():
    route = {"id": "r-c2", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True}],
             "transcript": "delete everything", "chat": True}
    reg = _ConfirmRegistry()
    w = _FakeWatcherSeq([route])
    w.classify_reply = lambda text, desc="": "no"      # the model said no
    b = Bridge(_Mgr(), reg, w)
    b.process("delete everything")
    assert b._pending is not None
    text, res, _ = b.process("no")
    assert reg.ran == []                       # declined: never runs
    assert b._pending is None
    assert "DECLINED" in text


def test_confirm_ignores_an_unrelated_followup():
    route = {"id": "r-c3", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True}],
             "transcript": "delete everything", "chat": True}
    reg = _ConfirmRegistry()
    follow = {"intent": "chat", "actions": [], "transcript": "never mind that"}
    b = Bridge(_Mgr(), reg, _FakeWatcherSeq([route, follow]))
    b.process("delete everything")
    assert b._pending is not None
    b.process("what's the weather in paris")   # a question, not a yes/no
    assert reg.ran == []                       # the pending action is dropped
    assert b._pending is None


def test_confirmed_run_uses_fresh_route_id():
    route = {"id": "r-c4", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True},
                         {"skill": "safe", "args": {}}],
             "transcript": "do the thing", "chat": True}
    reg = _ConfirmRegistry()
    w = _FakeWatcherSeq([route])
    w.classify_reply = lambda text, desc="": "yes"     # the model said yes
    b = Bridge(_Mgr(), reg, w)
    b.process("do the thing")
    seen_ids = []
    orig = reg.run_route

    def spy(r, m):
        seen_ids.append(r["id"])
        return orig(r, m)

    reg.run_route = spy
    b.process("yes")
    assert seen_ids == ["r-c4-confirmed"]
    assert reg.ran == ["safe", "danger"]      # only the blocked action, re-run


# --- local handler: compose from the REAL output (two-phase) ----------------

class _ComposingWatcher:
    """Routing watcher that also composes/asks, like the real one."""
    def __init__(self, route, compose_text="COMPOSED", ask_text="ASKED"):
        self._route, self.compose_text, self.ask_text = route, compose_text, ask_text
        self.compose_calls = []
        self.ask_calls = []

    def route(self, transcript, skills, history=None):
        return dict(self._route)

    def compose(self, transcript, result):
        self.compose_calls.append(result)
        return self.compose_text

    def ask(self, transcript, missing):
        self.ask_calls.append(missing)
        return self.ask_text


def test_compose_phrases_real_output_then_skips_agent():
    """The spoken line comes from the composer AFTER the skill ran, not from a
    guess inside the route."""
    route = {"intent": "skill", "confidence": 1.0, "answer": True, "chat": False,
             "actions": [{"skill": "calculator", "args": {"expr": "47*89"}}],
             "transcript": "what's 47 times 89"}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True,
                           "data": {"value": 4183}}],
              "failures": []}
    w = _ComposingWatcher(route, compose_text="Forty-one eighty-three.")
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("what's 47 times 89")
    assert text == ""                                   # OpenClaw skipped
    assert res["local_reply"] == "Forty-one eighty-three."
    assert res["forward_to_agent"] is False
    # the composer saw the ACTUAL result, not the transcript alone
    assert w.compose_calls and "4183" in json.dumps(w.compose_calls[0])


def test_ask_when_skill_refuses_for_missing_args():
    route = {"intent": "clarify", "confidence": 1.0, "answer": True,
             "chat": False,
             "actions": [{"skill": "music", "args": {"command": "play"}}],
             "transcript": "play some music"}
    result = {"handled": [], "results": [],
              "failures": [{"skill": "music", "error": "missing_args",
                            "missing": ["target"]}]}
    w = _ComposingWatcher(route, ask_text="What should I put on?")
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("play some music")
    assert text == ""
    assert res["local_reply"] == "What should I put on?"
    assert w.ask_calls == [["target"]]
    assert w.compose_calls == []


def test_hard_failure_forces_agent_despite_answer():
    """A real skill error must NOT be papered over: the agent gets the turn."""
    route = {"intent": "skill", "confidence": 1.0, "answer": True, "chat": False,
             "actions": [{"skill": "weather", "args": {"city": "Nowhere"}}],
             "transcript": "weather in nowhere"}
    result = {"handled": [], "results": [],
              "failures": [{"skill": "weather", "error": "skill_error"}]}
    w = _ComposingWatcher(route)
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("weather in nowhere")
    assert text != ""
    assert res.get("local_reply") is None
    assert "FAILED" in text
    assert w.compose_calls == []            # never invents a happy answer


def test_escalation_when_model_declines_to_answer():
    """answer=false keeps the classic handoff: agent phrases from tool output."""
    route = {"intent": "skill", "confidence": 1.0, "answer": False, "chat": True,
             "actions": [{"skill": "calculator", "args": {"expr": "1+1"}}],
             "transcript": "1+1"}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True,
                           "data": {"value": 2}}],
              "failures": []}
    w = _ComposingWatcher(route)
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("1+1")
    assert text != "" and "Do NOT call this tool again" in text
    assert res.get("local_reply") is None
    assert w.compose_calls == []


def test_composer_returning_none_falls_back_to_agent():
    """If the composer fails, the turn still reaches the agent - never silence."""
    route = {"intent": "skill", "confidence": 1.0, "answer": True, "chat": False,
             "actions": [{"skill": "calculator", "args": {"expr": "2+2"}}],
             "transcript": "2+2"}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True,
                           "data": {"value": 4}}],
              "failures": []}
    w = _ComposingWatcher(route, compose_text=None)
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("2+2")
    assert text != ""                       # degraded to the agent, not silence
    assert res.get("local_reply") is None


# --- no canned replies ------------------------------------------------------

def test_tool_speak_never_bypasses_the_composer():
    """A tool returning `speak` must NOT be read aloud verbatim.

    Canned lines ("That's 4183.") are banned: the composer always phrases the
    real result, so Spark varies its wording instead of repeating a template.
    """
    from sparkext.registry import Registry, Skill

    route = {"id": "r-f", "transcript": "what's 47 times 89",
             "intent": "skill", "confidence": 1.0, "answer": True,
             "chat": False,
             "actions": [{"skill": "calculator", "args": {"expr": "47*89"}}]}

    class _CtxMgr:
        class _E:
            id = "calculator"
            ctx = {"ext": "calculator"}
        extensions = {"calculator": _E()}

    reg = Registry()
    reg.register(Skill(name="calculator", args={"expr": {"type": "string"}},
                       fn=lambda a, ctx: {"ok": True, "speak": "That's 4183.",
                                          "data": {"value": 4183}},
                       ext_id="calculator"))
    w = _ComposingWatcher(route, compose_text="Forty-one eighty-three, give or take.")
    b = Bridge(_CtxMgr(), reg, w)
    text, res, _ = b.process("what's 47 times 89")
    assert res["local_reply"] == "Forty-one eighty-three, give or take."
    assert w.compose_calls, "the composer must have been consulted"


class _FakeWatcherSeq:
    """Returns queued routes in order, so one test can drive two utterances."""
    def __init__(self, routes):
        self._routes = list(routes)
        self.calls = []

    def route(self, transcript, skills, history=None):
        self.calls.append(transcript)
        return dict(self._routes.pop(0) if self._routes else
                    {"intent": "chat", "actions": [], "transcript": transcript})


class _ConfirmRegistry:
    """Emulates run_route's confirm gate: never runs a confirm:true action."""
    def __init__(self):
        self.ran = []

    def catalog(self):
        return []

    def run_route(self, route, manager):
        results = []
        handled = []
        needs = False
        for a in route.get("actions", []):
            if a.get("confirm"):
                needs = True
                results.append({"skill": a["skill"], "ok": False,
                                "error": "needs_confirmation"})
                continue
            self.ran.append(a["skill"])
            handled.append(a["skill"])
            results.append({"skill": a["skill"], "ok": True, "speak": "done"})
        return {"handled": handled, "results": results, "failures": [],
                "needs_confirmation": needs, "forward_to_agent": True}


def test_confirm_blocks_then_yes_runs_the_action():
    route = {"id": "r-c1", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True}],
             "transcript": "delete everything", "chat": True}
    reg = _ConfirmRegistry()
    w = _FakeWatcherSeq([route])
    w.classify_reply = lambda text, desc="": "yes"     # the model said yes
    b = Bridge(_Mgr(), reg, w)

    text, res, _ = b.process("delete everything")
    assert reg.ran == []                       # nothing ran on the first turn
    assert res["needs_confirmation"] is True
    assert "confirmation" in text.lower()
    assert b._pending is not None

    text2, res2, _ = b.process("yes")
    assert reg.ran == ["danger"]               # ran only after the yes
    assert res2["handled"] == ["danger"]
    assert b._pending is None


def test_confirm_no_drops_the_action():
    route = {"id": "r-c2", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True}],
             "transcript": "delete everything", "chat": True}
    reg = _ConfirmRegistry()
    w = _FakeWatcherSeq([route])
    w.classify_reply = lambda text, desc="": "no"      # the model said no
    b = Bridge(_Mgr(), reg, w)
    b.process("delete everything")
    assert b._pending is not None
    text, res, _ = b.process("no")
    assert reg.ran == []                       # declined: never runs
    assert b._pending is None
    assert "DECLINED" in text


def test_confirm_ignores_an_unrelated_followup():
    route = {"id": "r-c3", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True}],
             "transcript": "delete everything", "chat": True}
    reg = _ConfirmRegistry()
    follow = {"intent": "chat", "actions": [], "transcript": "never mind that"}
    b = Bridge(_Mgr(), reg, _FakeWatcherSeq([route, follow]))
    b.process("delete everything")
    assert b._pending is not None
    b.process("what's the weather in paris")   # a question, not a yes/no
    assert reg.ran == []                       # the pending action is dropped
    assert b._pending is None


def test_confirmed_run_uses_fresh_route_id():
    route = {"id": "r-c4", "intent": "skill",
             "actions": [{"skill": "danger", "args": {}, "confirm": True},
                         {"skill": "safe", "args": {}}],
             "transcript": "do the thing", "chat": True}
    reg = _ConfirmRegistry()
    w = _FakeWatcherSeq([route])
    w.classify_reply = lambda text, desc="": "yes"     # the model said yes
    b = Bridge(_Mgr(), reg, w)
    b.process("do the thing")
    seen_ids = []
    orig = reg.run_route

    def spy(r, m):
        seen_ids.append(r["id"])
        return orig(r, m)

    reg.run_route = spy
    b.process("yes")
    assert seen_ids == ["r-c4-confirmed"]
    assert reg.ran == ["safe", "danger"]      # only the blocked action, re-run


# --- local handler: compose from the REAL output (two-phase) ----------------

class _ComposingWatcher:
    """Routing watcher that also composes/asks, like the real one."""
    def __init__(self, route, compose_text="COMPOSED", ask_text="ASKED"):
        self._route, self.compose_text, self.ask_text = route, compose_text, ask_text
        self.compose_calls = []
        self.ask_calls = []

    def route(self, transcript, skills, history=None):
        return dict(self._route)

    def compose(self, transcript, result):
        self.compose_calls.append(result)
        return self.compose_text

    def ask(self, transcript, missing):
        self.ask_calls.append(missing)
        return self.ask_text


def test_compose_phrases_real_output_then_skips_agent():
    """The spoken line comes from the composer AFTER the skill ran, not from a
    guess inside the route."""
    route = {"intent": "skill", "confidence": 1.0, "answer": True, "chat": False,
             "actions": [{"skill": "calculator", "args": {"expr": "47*89"}}],
             "transcript": "what's 47 times 89"}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True,
                           "data": {"value": 4183}}],
              "failures": []}
    w = _ComposingWatcher(route, compose_text="Forty-one eighty-three.")
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("what's 47 times 89")
    assert text == ""                                   # OpenClaw skipped
    assert res["local_reply"] == "Forty-one eighty-three."
    assert res["forward_to_agent"] is False
    # the composer saw the ACTUAL result, not the transcript alone
    assert w.compose_calls and "4183" in json.dumps(w.compose_calls[0])


def test_ask_when_skill_refuses_for_missing_args():
    route = {"intent": "clarify", "confidence": 1.0, "answer": True,
             "chat": False,
             "actions": [{"skill": "music", "args": {"command": "play"}}],
             "transcript": "play some music"}
    result = {"handled": [], "results": [],
              "failures": [{"skill": "music", "error": "missing_args",
                            "missing": ["target"]}]}
    w = _ComposingWatcher(route, ask_text="What should I put on?")
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("play some music")
    assert text == ""
    assert res["local_reply"] == "What should I put on?"
    assert w.ask_calls == [["target"]]
    assert w.compose_calls == []


def test_hard_failure_forces_agent_despite_answer():
    """A real skill error must NOT be papered over: the agent gets the turn."""
    route = {"intent": "skill", "confidence": 1.0, "answer": True, "chat": False,
             "actions": [{"skill": "weather", "args": {"city": "Nowhere"}}],
             "transcript": "weather in nowhere"}
    result = {"handled": [], "results": [],
              "failures": [{"skill": "weather", "error": "skill_error"}]}
    w = _ComposingWatcher(route)
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("weather in nowhere")
    assert text != ""
    assert res.get("local_reply") is None
    assert "FAILED" in text
    assert w.compose_calls == []            # never invents a happy answer


def test_escalation_when_model_declines_to_answer():
    """answer=false keeps the classic handoff: agent phrases from tool output."""
    route = {"intent": "skill", "confidence": 1.0, "answer": False, "chat": True,
             "actions": [{"skill": "calculator", "args": {"expr": "1+1"}}],
             "transcript": "1+1"}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True,
                           "data": {"value": 2}}],
              "failures": []}
    w = _ComposingWatcher(route)
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("1+1")
    assert text != "" and "Do NOT call this tool again" in text
    assert res.get("local_reply") is None
    assert w.compose_calls == []


def test_composer_returning_none_falls_back_to_agent():
    """If the composer fails, the turn still reaches the agent - never silence."""
    route = {"intent": "skill", "confidence": 1.0, "answer": True, "chat": False,
             "actions": [{"skill": "calculator", "args": {"expr": "2+2"}}],
             "transcript": "2+2"}
    result = {"handled": ["calculator"],
              "results": [{"skill": "calculator", "ok": True,
                           "data": {"value": 4}}],
              "failures": []}
    w = _ComposingWatcher(route, compose_text=None)
    b = Bridge(_Mgr(), _FakeRegistry(result), w)
    text, res, r = b.process("2+2")
    assert text != ""                       # degraded to the agent, not silence
    assert res.get("local_reply") is None
