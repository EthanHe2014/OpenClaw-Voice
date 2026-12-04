"""Unit tests for the watcher router (fake Ollama, no live model).

The watcher must ALWAYS return a usable ROUTE, and must degrade to a plain
passthrough on any problem. These tests pin that invariant.
"""
import json

import pytest

from sparkext import watcher as watcher_mod
from sparkext.watcher import Watcher, ROUTE_SCHEMA


class _Resp:
    """Context-manager stand-in for urllib's response."""
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_urlopen(chat_payload, tags_ok=True):
    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            if not tags_ok:
                raise OSError("connection refused")
            return _Resp({"models": []})
        return _Resp({"message": {"content": json.dumps(chat_payload)}})
    return _open


SKILLS = [
    {"name": "calculator", "description": "math", "args": {"expr": {"type": "string"}}},
    {"name": "music", "description": "music", "args": {}},
]


def test_passthrough_on_empty():
    r = Watcher().route("", SKILLS)
    assert r["intent"] == "chat" and r["actions"] == []
    assert "empty" in r["notes"]


def test_passthrough_on_no_skills():
    r = Watcher().route("hello", [])
    assert r["intent"] == "chat" and "no skills" in r["notes"]


def test_passthrough_when_model_offline(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_urlopen({}, tags_ok=False))
    r = Watcher().route("what's 2+2", SKILLS)
    assert r["intent"] == "chat" and "model offline" in r["notes"]


def test_routes_a_skill(monkeypatch):
    payload = {"intent": "skill", "confidence": 1.0, "chat": True,
               "actions": [{"skill": "calculator", "args": {"expr": "47*89"},
                            "on_error": "skip"}]}
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_urlopen(payload))
    r = Watcher().route("what's 47 times 89", SKILLS)
    assert r["intent"] == "skill"
    assert r["actions"][0]["skill"] == "calculator"
    assert r["actions"][0]["args"]["expr"] == "47*89"


def test_unknown_skill_filtered_out(monkeypatch):
    payload = {"intent": "skill", "confidence": 1.0, "chat": True,
               "actions": [{"skill": "ghost", "args": {}}]}
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_urlopen(payload))
    r = Watcher().route("do a thing", SKILLS)
    # no valid actions left -> degrade to chat
    assert r["intent"] == "chat" and r["actions"] == []


def test_low_confidence_degrades_to_passthrough(monkeypatch):
    payload = {"intent": "skill", "confidence": 0.2, "chat": True,
               "actions": [{"skill": "calculator", "args": {"expr": "1"}}]}
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_urlopen(payload))
    r = Watcher(min_confidence=0.6).route("maybe math?", SKILLS)
    assert r["intent"] == "chat" and "low confidence" in r["notes"]


def test_bad_json_degrades(monkeypatch):
    class BadResp(_Resp):
        def read(self):
            return b"not json at all"

    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        return BadResp({})

    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen", _open)
    r = Watcher().route("hi", SKILLS)
    assert r["intent"] == "chat" and "router error" in r["notes"]


def test_history_is_sent_as_messages(monkeypatch):
    seen = {}

    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        seen["body"] = json.loads(req.data.decode())
        return _Resp({"message": {"content": json.dumps({
            "intent": "chat", "confidence": 0.9, "actions": [], "chat": True})}})

    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen", _open)
    Watcher(history=4).route("turn it down", SKILLS,
                             history=["play music", "louder"])
    roles = [m["role"] for m in seen["body"]["messages"]]
    assert roles.count("user") == 3  # 2 history turns + current, plus a system msg
    assert roles[0] == "system"
    assert "turn it down" in seen["body"]["messages"][-1]["content"]


def test_route_schema_shape():
    assert "actions" in ROUTE_SCHEMA["required"]
    assert ROUTE_SCHEMA["properties"]["intent"]["enum"] == [
        "skill", "chat", "mixed", "clarify", "noop"]


# --- context window: TurnBuffer ---------------------------------------------

from sparkext.watcher import TurnBuffer  # noqa: E402


def test_turnbuffer_keeps_only_the_last_n():
    tb = TurnBuffer(3)
    for t in ("a", "b", "c", "d"):
        tb.add(t)
    assert tb.recent() == ["b", "c", "d"]      # oldest evicted
    assert len(tb) == 3


def test_turnbuffer_recent_n_and_clear():
    tb = TurnBuffer(6)
    for t in ("one", "two", "three"):
        tb.add(t)
    assert tb.recent(2) == ["two", "three"]
    assert tb.recent(0) == []
    tb.clear()
    assert tb.recent() == []


def test_turnbuffer_dedups_consecutive_and_ignores_blank():
    tb = TurnBuffer(6)
    tb.add("hello")
    tb.add("hello")          # retried utterance
    tb.add("  ")
    tb.add("")
    assert tb.recent() == ["hello"]


def test_turnbuffer_size_zero_is_inert():
    tb = TurnBuffer(0)
    tb.add("anything")
    assert tb.recent() == [] and len(tb) == 0


def test_bridge_feeds_prior_turns_as_history(monkeypatch):
    # A fake watcher records the history it is handed.
    class _W:
        def __init__(self):
            self.hist = []

        def route(self, transcript, skills, history=None):
            self.hist.append((transcript, list(history or [])))
            return {"intent": "chat", "actions": [], "transcript": transcript}

    from sparkext.bridge import Bridge

    class _Reg:
        def catalog(self):
            return []

        def run_route(self, r, m):
            return {"handled": []}

    class _Mgr:
        extensions = {}

    w = _W()
    b = Bridge(_Mgr(), _Reg(), w, history_size=4)
    b.process("play some music")
    b.process("turn it down")
    # first turn: no history; second turn: the first utterance is history
    assert w.hist[0][1] == []
    assert w.hist[1][1] == ["play some music"]


# --- model fallback ---------------------------------------------------------

def test_fallback_uses_backup_when_primary_errors(monkeypatch):
    seen = []

    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        body = json.loads(req.data.decode())
        seen.append(body["model"])
        if body["model"] == "primary":
            raise OSError("primary down")
        return _Resp({"message": {"content": json.dumps({
            "intent": "chat", "confidence": 0.9, "actions": [], "chat": True})}})

    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen", _open)
    r = Watcher(model="primary", backups=["backup"]).route("hi", SKILLS)
    assert seen == ["primary", "backup"]        # tried primary, then backup
    assert r["intent"] == "chat"


def test_fallback_passthrough_when_all_models_error(monkeypatch):
    seen = []

    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        seen.append(json.loads(req.data.decode())["model"])
        raise OSError("nope")

    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen", _open)
    r = Watcher(model="primary", backups=["backup"]).route("hi", SKILLS)
    assert seen == ["primary", "backup"]
    assert r["intent"] == "chat"
    assert "all models" in r["notes"]


def test_no_backup_keeps_old_error_note(monkeypatch):
    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        raise OSError("down")

    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen", _open)
    r = Watcher(model="primary").route("hi", SKILLS)
    assert "router error" in r["notes"]
    assert "all models" not in r["notes"]      # single model -> old phrasing


def test_backup_matching_primary_is_dropped():
    assert Watcher(model="m", backups=["m", "other"]).backups == ["other"]


# --- native tool calling (the primary routing path) --------------------------

def _fake_tools_urlopen(tool_calls=None, content=""):
    """Fake Ollama that answers with tool_calls (or prose content)."""
    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        msg = {}
        if tool_calls:
            msg["tool_calls"] = [{"function": c} for c in tool_calls]
        msg["content"] = content
        return _Resp({"message": msg})
    return _open


def _call(name, **args):
    return {"name": name, "arguments": args}


def test_tool_calls_route_to_the_named_skill(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("calculator", expr="47*89")]))
    r = Watcher().route("what's 47 times 89", SKILLS)
    assert [a["skill"] for a in r["actions"]] == ["calculator"]
    assert r["actions"][0]["args"] == {"expr": "47*89"}
    # the skills cover the whole request, so the turn ends locally
    assert r["answer"] is True and r["chat"] is False


def test_needs_agent_escalates_with_no_actions(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("needs_agent")]))
    r = Watcher().route("tell me a joke", SKILLS)
    assert r["actions"] == []
    assert r["chat"] is True and r["answer"] is False
    assert "needs_agent" in r["notes"]


def test_skill_plus_needs_agent_runs_skill_and_escalates(monkeypatch):
    """A mixed turn: still run the skill, but let the agent finish the rest."""
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("calculator", expr="20*20"),
                                             _call("needs_agent")]))
    r = Watcher().route("what's 20 times 20 and tell me a joke", SKILLS)
    assert [a["skill"] for a in r["actions"]] == ["calculator"]
    assert r["chat"] is True            # escalate
    assert r["answer"] is False         # local skills do not cover it all
    assert "escalating" in r["notes"]


def test_no_calls_no_content_hands_the_turn_to_the_agent(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen(None, content=""))
    r = Watcher().route("hmm", SKILLS)
    assert r["actions"] == [] and r["chat"] is True


def test_prose_without_calls_does_not_invent_a_route(monkeypatch):
    """If the model ignores the schema and just talks, route nothing."""
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen(None, content="Sure thing, boss!"))
    r = Watcher().route("do something", SKILLS)
    assert r["actions"] == [] and r["chat"] is True


def test_legacy_json_body_still_routes(monkeypatch):
    """A model without tool support keeps working via the JSON path."""
    payload = {"intent": "skill", "confidence": 1.0, "chat": False,
               "answer": True,
               "actions": [{"skill": "calculator", "args": {"expr": "2+2"}}]}
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen(None, content=json.dumps(payload)))
    r = Watcher().route("what's 2 plus 2", SKILLS)
    assert [a["skill"] for a in r["actions"]] == ["calculator"]
    assert r["answer"] is True and r["chat"] is False


def test_unknown_tool_name_is_never_run(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("ghost")]))
    r = Watcher().route("summon a ghost", SKILLS)
    assert r["actions"] == []


def test_string_encoded_arguments_are_parsed(monkeypatch):
    """Ollama may hand back arguments as a JSON string."""
    calls = [{"name": "calculator", "arguments": '{"expr": "6*7"}'}]
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen(calls))
    r = Watcher().route("what's 6 times 7", SKILLS)
    assert r["actions"][0]["args"] == {"expr": "6*7"}


def test_request_sends_tools_context_and_keep_alive(monkeypatch):
    seen = {}

    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/api/tags"):
            return _Resp({"models": []})
        seen["body"] = json.loads(req.data.decode())
        return _Resp({"message": {"content": ""}})

    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen", _open)
    Watcher(num_ctx=8192, keep_alive="12h").route("hi", SKILLS)
    body = seen["body"]
    assert body["options"]["num_ctx"] == 8192
    assert body["keep_alive"] == "12h"
    names = [t["function"]["name"] for t in body["tools"]]
    assert "calculator" in names and watcher_mod.NEEDS_AGENT in names
    # "format" (the old forced-JSON schema) must NOT be sent on the tool path
    assert "format" not in body


def test_tool_specs_translate_arg_types():
    specs = watcher_mod._to_tool_specs([
        {"name": "clock", "description": "t", "args": {
            "what": {"type": "enum", "values": ["time", "date"]},
            "level": {"type": "number", "required": True},
            "label": {"type": "string"}}},
    ])
    fn = specs[0]["function"]
    assert fn["parameters"]["properties"]["what"]["enum"] == ["time", "date"]
    assert fn["parameters"]["properties"]["level"]["type"] == "number"
    assert fn["parameters"]["required"] == ["level"]


# --- music target grounding -------------------------------------------------
# Small models copy an argument from the PREVIOUS turn into the current one.
# Observed live: "play soft sleeping music" then "play some music" -> the router
# re-emitted target "soft sleeping music", so the user kept hearing the old
# choice and was told that is what they asked for. The prompt could not stop it;
# the router drops a target that is not in the current transcript.

MUSIC_SKILLS = [
    {"name": "music", "description": "Control music", "args": {
        "command": {"type": "enum", "values": ["play", "stop", "volume"],
                    "required": True},
        "target": {"type": "string"},
        "level": {"type": "number"}}},
]


def test_music_target_from_an_earlier_turn_is_dropped(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("music", command="play",
                                                   target="soft sleeping music")]))
    r = Watcher().route("play some music", MUSIC_SKILLS,
                        history=["play soft sleeping music"])
    args = r["actions"][0]["args"]
    assert "target" not in args, "stale target from history must not survive"
    assert args["command"] == "play"


def test_music_target_named_this_turn_is_kept(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("music", command="play",
                                                   target="soft sleeping music")]))
    r = Watcher().route("I want to listen to some soft sleeping music",
                        MUSIC_SKILLS)
    assert r["actions"][0]["args"]["target"] == "soft sleeping music"


def test_music_target_kept_when_user_refers_back(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("music", command="play",
                                                   target="菊次郎的夏天")]))
    r = Watcher().route("play that again", MUSIC_SKILLS,
                        history=["play 菊次郎的夏天"])
    assert r["actions"][0]["args"]["target"] == "菊次郎的夏天"


def test_music_liked_target_is_never_stripped(monkeypatch):
    monkeypatch.setattr(watcher_mod.urllib.request, "urlopen",
                        _fake_tools_urlopen([_call("music", command="play",
                                                   target="liked")]))
    r = Watcher().route("play some music", MUSIC_SKILLS)
    assert r["actions"][0]["args"]["target"] == "liked"
