"""Watcher — the local LLM handler.

Sees the STT transcript (+ a little history), decides what should happen, and
emits a ROUTE (see WATCHER.md). It never runs a skill itself (the deterministic
runner does), but it MAY finish the turn: when the route fully covers what the
user asked, it writes its own spoken `reply` and OpenClaw is skipped entirely.

Brain: a local model via Ollama using NATIVE TOOL CALLING. The skills are sent as
function definitions and the model answers with `tool_calls`, which is both more
accurate and much cheaper per turn than making it hand-write a JSON document
(measured on this Mac, 20-utterance corpus: 20/20 routed at 1.84s median, versus
3.31s for the JSON-schema prompt — the JSON route burns ~40 tokens on braces and
field names the tool-call format does not need, and generation is the whole cost).

Escalation is signalled by a sentinel tool `needs_agent`: the model calls it when
any part of the message needs something the skills cannot do. It is a routing
flag, never an executable skill.

Backward compatibility: if a model returns no `tool_calls`, any JSON body it did
return is parsed against the legacy ROUTE_SCHEMA, so a model without tool support
behaves exactly as before.

On ANY problem (model down, timeout, unparseable output, low confidence, no
reply) it returns a plain PASSTHROUGH route — the system then behaves exactly
like before. This is the invariant that makes it safe.
"""
import json
import re
import time
import uuid
import urllib.request
from collections import deque


# --- the legacy JSON schema (kept as a fallback parser) ----------------------
# The sentinel the model calls to say "part of this is beyond the skills".
NEEDS_AGENT = "needs_agent"


# Option enums the registry enforces, so the model cannot hand a skill a value
# the runner will reject.
_ARG_TYPES = {"number": "number", "enum": "string", "bool": "boolean",
              "boolean": "boolean", "duration": "string", "date": "string",
              "string": "string"}


def _norm(text):
    """Lowercase, drop punctuation except apostrophes, collapse spaces."""
    return re.sub(r"[^a-z0-9' ]", "", (text or "").lower()).strip()


def _mentions(text, target):
    """Is `target` grounded in `text`? Compares normalized forms + tokens.

    Used to reject an argument the router copied from an earlier turn instead of
    from the current utterance.
    """
    # CJK titles have no spaces and `_norm` strips them, so check these first.
    cjk = [ch for ch in (target or "") if "\u4e00" <= ch <= "\u9fff"]
    if cjk and all(ch in text for ch in cjk):
        return True

    a, b = _norm(text), _norm(target)
    if not b:
        return False
    if b in a:
        return True
    # Allow a partial: "soft sleeping music" from "some soft sleeping music".
    words = [w for w in b.split() if len(w) >= 3]
    if words and all(w in a for w in words):
        return True
    return False


def _to_tool_specs(skills):
    """Render the registry catalog as Ollama/OpenAI function definitions.

    Kept minimal on purpose: the whole point of this format is that the model
    emits only names and values, so the per-turn grammar cost collapses.
    """
    specs = []
    for s in skills:
        props, required = {}, []
        for name, spec in (s.get("args") or {}).items():
            t = (spec.get("type") or "string").lower()
            p = {"type": _ARG_TYPES.get(t, "string")}
            if t == "enum" and spec.get("values"):
                p["enum"] = list(spec["values"])
            # An arg-level note is the cheapest place to teach the mapping the
            # model must make ("my liked songs" -> liked). Only sent when the
            # skill declares one, so tools that need no help pay nothing.
            if spec.get("description"):
                p["description"] = spec["description"]
            props[name] = p
            if spec.get("required"):
                required.append(name)
        specs.append({"type": "function", "function": {
            "name": s["name"],
            "description": s.get("description") or s["name"],
            "parameters": {"type": "object", "properties": props,
                           "required": required},
        }})
    specs.append({"type": "function", "function": {
        "name": NEEDS_AGENT,
        "description": ("Takes NO arguments. Call this when ANY part of the "
                        "user's message needs something the skills cannot do: "
                        "general knowledge, opinions, advice, reasoning, jokes, "
                        "chit-chat or conversation."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    }})
    return specs


_TOOL_SYSTEM = (
    "You are the ROUTER for a voice assistant named Spark, speaking to Ethan.\n"
    "Call the skills his CURRENT message needs, with machine-normalized "
    "arguments - convert natural language into exactly the value the skill "
    "expects.\n\n"
    "- One skill per distinct job; a message may need several, or none.\n"
    "- NEVER invent a value. No place named? Call weather with no city. "
    "Something required missing? Omit it rather than guess.\n"
    "- calculator `expr`: digits and + - * / ( ) ** only ('times'->*, "
    "'plus'->+, 'minus'->-, 'divided by'->/, 'squared'->**2, 'to the Nth "
    "power'->**N).\n"
    "- Call `needs_agent` (no arguments) whenever ANY part of the message "
    "needs general knowledge, opinions, advice, reasoning, jokes or chit-chat. "
    "Never answer those yourself and never put them in an argument.\n"
    "- Pure chit-chat: call only `needs_agent`. Nothing needed at all: call "
    "no functions.\n"
    "- Earlier user turns are context: use them ONLY to resolve pronouns "
    "('turn it down' -> music volume). Route only what the CURRENT turn asks.\n"
    "- A fresh music request carries its OWN target. If he says 'play some "
    "music' after asking for a specific kind, do NOT copy the earlier target "
    "forward - omit it and let the tool pick. Only repeat a target when he "
    "refers back to it ('play that again', 'more of this').\n"
)


# The JSON schema the legacy (non-tool-calling) path still emits.
ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["skill", "chat", "mixed", "clarify", "noop"]},
        "confidence": {"type": "number"},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "skill": {"type": "string"},
                    "args": {"type": "object"},
                    "missing": {"type": "array", "items": {"type": "string"}},
                    "depends_on": {"type": ["integer", "null"]},
                    "confirm": {"type": "boolean"},
                    "on_error": {"type": "string", "enum": ["skip", "ask", "abort"]}
                },
                "required": ["skill", "args"]
            }
        },
        "chat": {"type": "boolean"},
        "clarify": {"type": ["string", "null"]},
        "answer": {"type": "boolean"},
        "notes": {"type": "string"}
    },
    "required": ["intent", "confidence", "actions", "chat"]
}


# The composer gets NO example replies: any example becomes a template the model
# parrots back. It is grounded in the real tool output and free to phrase it.
# Kept short deliberately: this runs on EVERY locally-answered turn, so each
# sentence of these instructions is a per-turn cost.
PLAIN_ACTIONS = {
    "music": "putting something on",
    "volume": "changing the volume",
    "sysvolume": "changing the volume",
    "timer": "setting a timer",
    "reminder": "setting a reminder",
    "clock": "checking the time",
    "weather": "checking the weather",
    "screenshot": "taking a screenshot",
    "app": "opening the app",
    "calendar": "checking your calendar",
    "note": "saving a note",
    "todo": "updating your list",
    "dnd": "switching focus mode",
    "health": "checking the machine",
    "timerun": "running the command",
}


def _plain_action_name(skill):
    """Turn a skill id into words a person would say.

    The composer is a 3B model. Handing it "music: done" made it answer
    "Play command" - it echoed the raw token instead of describing anything.
    Plain phrases give it something speakable to work from.
    """
    s = (skill or "").strip().lower()
    return PLAIN_ACTIONS.get(s) or "what you asked for"

COMPOSE_SYSTEM = (
    "You are Spark, a warm, quick-witted voice assistant talking out loud to "
    "Ethan. You already ran his request; the ACTUAL result is below.\n\n"
    "Write the single thing you will SAY to him, right now, as speech.\n\n"
    "Rules:\n"
    "- Speak naturally, the way a friend talks. Vary your wording; never sound "
    "like a template or a form letter.\n"
    "- Be brief: one or two sentences. This is out loud, not an essay.\n"
    "- Ground every fact in the result given to you. Never invent a number, "
    "time, place or outcome. If the result is thin, say less rather than guess.\n"
    "- Plain spoken English. No markdown, no emoji, no lists, no field names, "
    "no JSON, no skill names, no 'according to the tool'.\n"
    "- Do not mention that a tool or skill ran. Just tell him the thing.\n"
    "- Reply with the spoken words ONLY. No quotes, no preamble."
)

ASK_SYSTEM = (
    "You are Spark, a warm voice assistant talking out loud to Ethan.\n\n"
    "You were about to do what he asked, but you are missing something you need."
    "\n\nAsk him for it in your own words.\n\n"
    "Rules:\n"
    "- One short natural sentence, the way a friend would ask.\n"
    "- Ask only for what is actually missing. Do not guess an answer.\n"
    "- Do not say 'parameter', 'argument', 'required field' or any system word.\n"
    "- Plain spoken English, no markdown, no emoji, no quotes.\n"
    "- Reply with the spoken words ONLY."
)


# --- reply classification (replaces keyword matching) -----------------------
# A pending confirmation must be resolved from what the user MEANT, not from a
# word list. "Stop the music" must not count as declining, and "yeah go on then"
# must count as accepting. A 15-token classification costs ~1.2s and is only paid
# on the rare turn that follows a gated action.
INTENT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string",
                    "enum": ["yes", "no", "unrelated"]},
        "confidence": {"type": "number"},
    },
    "required": ["verdict", "confidence"],
}

INTENT_SYSTEM = (
    "You are reading Ethan's reply to a question Spark asked before doing "
    "something on his Mac.\n\n"
    "Classify what he MEANT:\n"
    "- 'yes' - he agrees / wants it done / gives a go-ahead, however he phrases "
    "it ('sure', 'go for it', 'yeah do that', 'mhm', 'why not').\n"
    "- 'no' - he declines or cancels it ('no', 'nah', 'forget it', 'not now').\n"
    "- 'unrelated' - he is asking for something ELSE instead, or did not answer "
    "the question at all. A new command is UNRELATED, even if it contains words "
    "like 'stop' or 'no' ('stop the music', 'no, what's the weather').\n\n"
    "Judge the intent, not the keywords."
)


def _passthrough(transcript, why):
    return {
        "v": 1, "id": "r-" + uuid.uuid4().hex[:6],
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tz": time.strftime("%Z"), "transcript": transcript,
        "intent": "chat", "confidence": 0.0, "actions": [],
        "chat": True, "clarify": None, "answer": False,
        "notes": f"passthrough ({why})",
    }


class TurnBuffer:
    """Bounded ring of the last few user utterances (oldest first).

    The watcher sees these so it can resolve pronouns/ellipsis ("turn *it*
    down"). Stdlib only, O(1) push, and it can never raise into the pipeline:
    a bad push just yields empty history, i.e. exactly the old behaviour.
    """

    def __init__(self, size=6):
        self.size = max(0, int(size))
        self._turns = deque(maxlen=self.size)

    def add(self, text):
        t = (text or "").strip()
        if not t or self.size == 0:
            return
        if self._turns and self._turns[-1] == t:
            return                      # a retried/duplicated utterance
        self._turns.append(t)

    def recent(self, n=None):
        if self.size == 0 or not self._turns:
            return []
        n = self.size if n is None else max(0, int(n))
        if n == 0:
            return []
        return list(self._turns)[-n:]

    def clear(self):
        self._turns.clear()

    def __len__(self):
        return len(self._turns)


_RULES = (
        "You are also a GRADER/NORMALIZER: you translate the user's spoken "
        "words into the EXACT argument values the skill expects. The skills "
        "are dumb - they do not understand natural language, so YOU must "
        "convert. Never pass a natural-language phrase as an argument.\n\n"
        "Rules:\n"
        "- If the message maps to one or more skills, list them in `actions` "
        "with their args. Use intent 'skill' (only skills) or 'mixed' (skills "
        "plus something to say).\n"
        "- If it is only conversation, use intent 'chat' with no actions.\n"
        "- NORMALIZE args to machine form. For calculator 'expr': emit a plain "
        "arithmetic expression with digits and these only: + - * / ( ) **. "
        "Convert spoken words: times/multiplied by -> *, plus/add -> +, "
        "minus/take away -> -, divided by/over -> /, % -> %, 'squared' -> **2, "
        "'cubed' -> **3, 'to the Nth power' -> **N, and the symbols x/\u00d7 -> *, "
        "\u00f7 -> /. Example: '100\u00d73 to the third power' -> expr '100*3**3'.\n"
        "- For music 'volume': put a number 0-100 in `level` (louder->80, "
        "quieter->40, full/max->100, mute->0). Never pass words as the number.\n"
        "- For music 'play': `target` is free text - copy what the user asked "
        "for in their own words, including a mood or activity ('soft sleeping "
        "music', 'chill lofi', 'relaxing piano', 'something for studying'). The "
        "tool searches NetEase for it, so DO NOT try to invent a song title or "
        "'translate' the mood into something else. Only use the special value "
        "'liked' when they actually said liked/favourite songs. If they just "
        "said 'play some music' with no choice at all, omit `target` - the tool "
        "defaults to liked songs.\n"
        "- For weather: put a plain place name in `city` (e.g. 'Beijing', "
        "'Shanghai', 'San Francisco'); never pass a full sentence.\n"
        "- For times: pass the literal phrase like 'in 20 minutes' / '3pm'; do "
        "NOT compute absolute datetimes yourself.\n"
        "- If a required arg is unknown, put its name in `missing` and do NOT guess.\n"
        "- Set `answer` true when the available skills can FULLY satisfy the request "
        "(the result will be spoken to the user). Set `answer` false when the "
        "request needs anything the skills cannot do - general knowledge, jokes, "
        "opinions, reasoning, chit-chat - so the bigger assistant takes it.\n"
        "- When `answer` is true, also set `chat` false: the turn ends locally. "
        "When `answer` is false, set `chat` true: the turn escalates.\n"
        "- If the whole request is ambiguous, use intent 'clarify' and put the "
        "question in `clarify`.\n"
        "- Set confidence 0..1. If unsure, prefer 'chat' with low confidence.\n"
        "- `chat` and `answer` must agree: answer true -> chat false; answer false "
        "-> chat true.\n"
        "- Earlier user turns may appear before the current one as context. \n"
        "  Use them ONLY to resolve pronouns/ellipsis (e.g. 'turn it down' -> \n"
        "  music volume, 'do it again' -> the previous skill). Do NOT act on a \n"
        "  previous request again; route only what the CURRENT turn asks. When \n"
        "  you lean on a prior turn, name it in `context_used`.\n\n"
        "Examples:\n"
        "  user: \"what's 47 times 89\" -> {\"intent\":\"skill\",\"confidence\":1,"
        "\"actions\":[{\"skill\":\"calculator\",\"args\":{\"expr\":\"47*89\"},"
        "\"on_error\":\"skip\"}],\"chat\":false,\"answer\":true}\n"
        "  user: \"play some music\" -> {\"intent\":\"skill\",\"confidence\":1,"
        "\"actions\":[{\"skill\":\"music\",\"args\":{\"command\":\"play\"},"
        "\"on_error\":\"skip\"}],\"chat\":false,\"answer\":true}\n"
        "  user: \"I want to listen to some soft sleeping music\" -> "
        "{\"intent\":\"skill\",\"confidence\":1,\"actions\":[{\"skill\":\"music\","
        "\"args\":{\"command\":\"play\",\"target\":\"soft sleeping music\"},"
        "\"on_error\":\"skip\"}],\"chat\":false,\"answer\":true}\n"
        "  user: \"what's 100\u00d73 to the third power\" -> {\"intent\":\"skill\","
        "\"confidence\":1,\"actions\":[{\"skill\":\"calculator\","
        "\"args\":{\"expr\":\"100*3**3\"},\"on_error\":\"skip\"}],"
        "\"chat\":false,\"answer\":true}\n"
        "  user: \"play my liked songs\" -> {\"intent\":\"skill\",\"confidence\":1,"
        "\"actions\":[{\"skill\":\"music\",\"args\":{\"command\":\"play\","
        "\"target\":\"liked\"},\"on_error\":\"skip\"}],\"chat\":false,"
        "\"answer\":true}\n"
        "  user: \"stop the music\" -> {\"intent\":\"skill\",\"confidence\":1,"
        "\"actions\":[{\"skill\":\"music\",\"args\":{\"command\":\"stop\"},"
        "\"on_error\":\"skip\"}],\"chat\":false,\"answer\":true}\n"
        "  user: \"turn the music up\" -> {\"intent\":\"skill\",\"confidence\":1,"
        "\"actions\":[{\"skill\":\"music\",\"args\":{\"command\":\"volume\","
        "\"level\":80},\"on_error\":\"skip\"}],\"chat\":false,"
        "\"answer\":true}\n"
        "  user: \"what's the weather in Beijing\" -> {\"intent\":\"skill\","
        "\"confidence\":1,\"actions\":[{\"skill\":\"weather\","
        "\"args\":{\"city\":\"Beijing\"},\"on_error\":\"skip\"}],"
        "\"chat\":false,\"answer\":true}\n"
        "  user: \"tell me a joke\" -> {\"intent\":\"chat\",\"confidence\":0.9,"
        "\"actions\":[],\"chat\":true}"
)


class Watcher:
    def __init__(self, model="qwen2.5:7b", url="http://127.0.0.1:11434",
                 min_confidence=0.6, timeout=8.0, history=6, verbose=False,
                 backups=None, num_ctx=8192, keep_alive="12h"):
        self.model = model
        self.url = url.rstrip("/")
        self.min_confidence = min_confidence
        self.timeout = timeout
        self.history = history
        self.verbose = verbose
        # Context window. Ollama defaults to 4096 (and many builds to 2048), which
        # silently truncates the skill catalog plus history. 8192 covers the real
        # prompt with room to spare and costs no measurable time on prefills this
        # small — prompt processing is ~0.08s for 1.2k tokens on this Mac; the
        # turn cost is entirely generation.
        self.num_ctx = int(num_ctx)
        # Keep the model resident. Ollama unloads after ~5 min idle, and a cold
        # load costs ~10s extra (measured) versus ~2s warm. This is what made
        # every turn look like it "went to OpenClaw".
        self.keep_alive = keep_alive
        # Backup local models to try, in order, if the primary errors. All share
        # the same Ollama server; an uninstalled name just fails and is skipped.
        self.backups = [m for m in (backups or []) if m and m != model]

    def _models(self):
        """Models to attempt, primary first."""
        return [self.model] + list(self.backups)

    def available(self):
        """Is the local model server up?"""
        try:
            with urllib.request.urlopen(self.url + "/api/tags", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def _catalog(self, skills):
        """Render the skill catalog the model chooses from. `skills` is a list of
        dicts (from the registry) with name/description/args/examples."""
        lines = []
        for s in skills:
            args = ", ".join(
                f"{k}:{v.get('type','string')}" + ("" if v.get("required") else "?")
                for k, v in (s.get("args") or {}).items()) or "(no args)"
            lines.append(f"- {s['name']}: {s.get('description','')}  args[{args}]")
        return "\n".join(lines) if lines else "(no skills available)"

    def _system_prompt(self, skills, now=None, tz=None):
        """Build the routing prompt.

        The catalog and rules are the slow, cacheable part, so they are kept
        byte-identical between turns. The clock is NOT embedded: it changes every
        minute and would invalidate Ollama's prefix cache, turning a ~3s call into
        a ~20s one (measured). Skills that need the time call `ctx.now()`
        themselves, and relative phrases are resolved downstream.
        """
        head = (
            "You are the ROUTER for a voice assistant. You decide what should "
            "happen: which skills to run, with which arguments. You do NOT write "
            "the spoken answer - a separate step phrases it from the real result.\n\n"
            "Available skills:\n" + self._catalog(skills) + "\n\n"
        )
        return head + _RULES

    def _post(self, body):
        """One POST to /api/chat. Isolated so the fallback loops stay trivial."""
        req = urllib.request.Request(
            self.url + "/api/chat", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode())

    def _ask(self, model, msgs, tools=None):
        """One router call. Returns (names, args_list, legacy_dict_or_None).

        Primary shape is native tool calling: the model replies with `tool_calls`.
        If it replies with no calls but the content happens to be a JSON route
        document, that is returned as `legacy` so a model without tool support
        still routes exactly as it used to.
        """
        body = {"model": model, "messages": msgs, "stream": False,
                "options": {"temperature": 0, "num_ctx": self.num_ctx},
                "keep_alive": self.keep_alive}
        if tools:
            body["tools"] = tools
        resp = self._post(body)
        msg = resp.get("message") or {}
        calls = msg.get("tool_calls") or []
        names, args = [], []
        for c in calls:
            fn = c.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            a = fn.get("arguments")
            if isinstance(a, str):
                try:
                    a = json.loads(a) if a.strip() else {}
                except ValueError:
                    a = {}
            names.append(name)
            args.append(a if isinstance(a, dict) else {})
        if names:
            return names, args, None
        # No tool calls: try the legacy JSON body (also the path for tool-less
        # models, and what the tests pin).
        content = (msg.get("content") or "").strip()
        legacy = None
        if content.startswith("{"):
            try:
                legacy = json.loads(content)
            except ValueError:
                legacy = None
        return [], [], legacy

    def route(self, transcript, skills, history=None, ambient=None):
        """Return a ROUTE dict. Always returns something usable.

        Tries the primary model, then each backup, and only degrades to a plain
        passthrough if every model errors (the safe invariant; see WATCHER.md).

        ONE model call decides everything: which skills run, with which args, and
        whether the turn escalates. Nothing is spoken here.
        """
        transcript = (transcript or "").strip()
        if not transcript:
            return _passthrough(transcript, "empty")
        if not skills:
            return _passthrough(transcript, "no skills")
        if not self.available():
            return _passthrough(transcript, "model offline")

        # Ambient one-liners from extensions (e.g. "Watchdog: battery 12%") ride
        # in the system message so the tiny router can answer "how much battery"
        # without a tool call. They are appended AFTER the constant block, so
        # Ollama's prefix cache still matches the fixable part.
        _amb = [a for a in (ambient or []) if a]
        sys_text = _TOOL_SYSTEM + ("\n\nLive machine state (factual, do not invent):\n"
                                   + "\n".join(_amb) if _amb else "")
        msgs = [{"role": "system", "content": sys_text}]
        for turn in (history or [])[-self.history:]:
            # Label prior turns explicitly. Unlabelled user messages make a small
            # model treat them as part of the current request and re-run their
            # skills (observed: actions accumulating turn after turn).
            msgs.append({"role": "user", "content":
                         f"[earlier turn, already answered - do NOT repeat or act on "
                         f"this] {turn}"})
            msgs.append({"role": "assistant", "content":
                         "[noted as past context only]"})
        msgs.append({"role": "user", "content": transcript})

        tools = _to_tool_specs(skills)
        names = None
        args = []
        legacy = None
        tried, last_err = [], None
        for model in self._models():
            tried.append(model)
            try:
                names, args, legacy = self._ask(model, msgs, tools)
                break
            except Exception as e:
                last_err = e
                if self.verbose:
                    print(f"[watcher] model {model} failed: {type(e).__name__}")
                continue
        if names is None:
            why = ("router error all models" if len(tried) > 1 else
                   "router error")
            # Name the real cause. A bare "passthrough" hides a timeout behind
            # silence, which is how the 15s-vs-21s bug went unnoticed for days.
            note = f"passthrough ({why}: {type(last_err).__name__})" \
                if last_err else f"passthrough ({why})"
            r = _passthrough(transcript, note)
            r["notes"] = note
            return r

        if names:
            route = self._route_from_calls(transcript, skills, names, args)
            route["actions"] = self._sanitize(transcript, route.get("actions") or [])
            return route
        # No tool calls. Either the model spoke prose with nothing to do (a plain
        # chat turn) or it emitted a legacy JSON route. Both are safe.
        if legacy:
            route = self._route_from_legacy(transcript, skills, legacy)
            route["actions"] = self._sanitize(transcript, route.get("actions") or [])
            return route
        return self._route_from_calls(transcript, skills, [], [])

    def _envelope(self, transcript, intent, conf, actions, chat, answer,
                  clarify=None, notes=""):
        return {
            "v": 1, "id": "r-" + uuid.uuid4().hex[:6],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tz": time.strftime("%Z"), "transcript": transcript,
            "intent": intent, "confidence": round(conf, 3),
            "actions": actions, "chat": chat,
            "clarify": clarify, "answer": answer, "notes": notes,
        }

    def _action(self, skill, args):
        return {"skill": skill, "args": args or {}, "missing": [],
                "depends_on": None, "confirm": False,
                "on_error": "skip", "timeout_ms": 3000}

    def _sanitize(self, transcript, actions):
        """Drop values the model lifted from earlier turns, not this one.

        Small models leak context: after "play soft sleeping music", a plain
        "play some music" came back with `target: "soft sleeping music"` copied
        from history, so the user kept hearing the previous choice and the reply
        claimed that is what they meant. Prompt wording could not stop it, so the
        rule is enforced here: a music target must be traceable to THIS
        transcript, unless the user referred back to the earlier choice.
        """
        text = (transcript or "").lower()
        backref = any(w in text for w in (
            "again", "that", "this", "same", "it", "more", "continue",
            "keep", "another", "again", "previous", "last"))
        if backref:
            return actions
        for a in actions:
            if a.get("skill") != "music":
                continue
            args = a.get("args") or {}
            if (args.get("command") or "").lower() != "play":
                continue
            target = (args.get("target") or "").strip()
            if not target or target.lower() == "liked":
                continue
            if _mentions(text, target):
                continue
            args.pop("target", None)
        return actions

    def _route_from_calls(self, transcript, skills, names, args):
        """Assemble a ROUTE from the model's tool calls.

        A call to the sentinel means "escalate"; any real skills still run so the
        agent receives their output. With no calls at all there is nothing to run
        and nothing the local model can answer, so the agent takes the turn.
        """
        known = {s["name"] for s in skills}
        actions, escalate = [], False
        for name, a in zip(names, args):
            if name == NEEDS_AGENT:
                escalate = True
                continue
            if name not in known:
                continue            # never run something we do not own
            actions.append(self._action(name, a))

        if not actions:
            return self._envelope(transcript, "chat", 1.0, [], True, False,
                                  notes="needs_agent" if escalate else "nothing to run")
        # The turn ends locally only when every part of it is covered by skills.
        answer = not escalate
        return self._envelope(
            transcript, "skill", 1.0, actions,
            chat=escalate, answer=answer,
            notes="" if answer else "escalating (part needs the agent)")

    def _route_from_legacy(self, transcript, skills, data):
        """The original JSON-document path, unchanged in behaviour."""
        conf = float(data.get("confidence", 0) or 0)
        if data.get("intent") in ("skill", "mixed") and conf < self.min_confidence:
            return _passthrough(transcript, f"low confidence {conf:.2f}")

        known = {s["name"] for s in skills}
        actions = []
        for a in (data.get("actions") or []):
            if a.get("skill") not in known:
                continue
            actions.append({
                "skill": a["skill"],
                "args": a.get("args") or {},
                "missing": a.get("missing") or [],
                "depends_on": a.get("depends_on"),
                "confirm": bool(a.get("confirm", False)),
                "on_error": a.get("on_error", "skip"),
                "timeout_ms": a.get("timeout_ms", 3000),
            })
        intent = data.get("intent", "chat")
        if intent in ("skill", "mixed") and not actions:
            intent = "chat"

        # True when the local skills can fully satisfy the turn; the composer then
        # phrases the REAL tool output and the agent is skipped.
        answer = bool(data.get("answer", False))
        chat = bool(data.get("chat", True))
        if answer:
            chat = False          # answer and chat are two sides of one switch

        return self._envelope(transcript, intent, conf, actions, chat, answer,
                              clarify=data.get("clarify"),
                              notes=data.get("notes", ""))

    # --- speaking: phrase the REAL outcome, never a template -----------------
    def _plain(self, text):
        """Take the model's spoken line and strip anything that is not speech."""
        t = (text or "").strip()
        if not t:
            return None
        # A model asked for speech sometimes still wraps it in quotes.
        if len(t) > 1 and t[0] in "\"\u201c'" and t[-1] in "\"\u201d'":
            t = t[1:-1].strip()
        t = t.replace("**", "").replace("`", "")
        if not t:
            return None
        # Reject obvious non-speech (JSON, lists, field names) rather than read it.
        if t.startswith("{") or t.startswith("["):
            return None
        if "\n" in t:
            t = " ".join(part.strip() for part in t.splitlines() if part.strip())
        return t or None

    def compose(self, transcript, result):
        """Speak the REAL tool output. Returns None if the model cannot.

        This runs AFTER skills executed, so it phrases actual data instead of
        guessing. No example replies are provided anywhere: an example becomes a
        template that a small model parrots back.
        """
        parts = []
        for r in result.get("results") or []:
            if not r.get("ok"):
                continue
            out = r.get("speak")
            if out is None:
                out = r.get("data")
            if out is None:
                out = "done"
            if isinstance(out, (dict, list)):
                out = json.dumps(out, ensure_ascii=False)
            # NEVER feed the model raw skill names: a weak 3B model echoes
            # "music: done" back as "Play command". Describe what happened
            # in plain words instead.
            action = _plain_action_name(r.get("skill") or "")
            parts.append(f"{action}: {out}")
        if not parts:
            return None
        user = (f"Ethan said: {transcript}\n\n"
                f"What actually happened:\n" + "\n".join(parts) +
                "\n\nNow say it to him out loud, in your own words.")
        msgs = [{"role": "system", "content": COMPOSE_SYSTEM},
                {"role": "user", "content": user}]
        forbidden = ("music", "sysvolume", "timerun", "skill", "command", "tool")
        for model in self._models():
            try:
                out = self._plain(self._chat_text(model, msgs)) or ""
            except Exception as e:
                if self.verbose:
                    print(f"[watcher] compose {model} failed: {type(e).__name__}")
                continue
            # Guard: a raw skill name or the word "command" means the model
            # echoed the input instead of speaking. Drop it and try the next
            # model rather than saying "Play command" out loud.
            low = out.lower()
            if out and not any(w in low for w in forbidden):
                return out
        return None

    def ask(self, transcript, missing):
        """Ask the user for exactly what is missing, in the model's own words."""
        user = (f"Ethan said: {transcript}\n\n"
                f"You still need: {', '.join(missing)}\n\n"
                "Ask him for it.")
        msgs = [{"role": "system", "content": ASK_SYSTEM},
                {"role": "user", "content": user}]
        for model in self._models():
            try:
                return self._plain(self._chat_text(model, msgs))
            except Exception as e:
                if self.verbose:
                    print(f"[watcher] ask {model} failed: {type(e).__name__}")
        return None

    def _chat_text(self, model, msgs, max_tokens=64, fmt=None):
        """Free-form (unconstrained) chat call returning the raw text.

        `num_predict` is a hard cap on generated tokens. Speech here is one or two
        sentences, and on this Mac a token costs ~80ms, so an uncapped call could
        run on for tens of seconds. The cap bounds the worst case at ~5s.
        """
        body = {"model": model, "messages": msgs, "stream": False,
                "options": {"temperature": 0.7, "num_ctx": self.num_ctx,
                            "num_predict": max_tokens},
                "keep_alive": self.keep_alive}
        if fmt:
            body["format"] = fmt
        resp = self._post(body)
        return (resp.get("message") or {}).get("content") or ""

    def classify_reply(self, text, pending_desc=""):
        """Decide whether `text` accepts, declines, or ignores a pending action.

        Returns 'yes' / 'no' / 'unrelated', or None if the model cannot be
        consulted. The caller treats None as 'let the normal pipeline handle it',
        which never runs a gated action by accident.
        """
        user = ("Spark asked whether to run: " + (pending_desc or "an action")
                + "\n\nEthan replied: " + (text or ""))
        msgs = [{"role": "system", "content": INTENT_SYSTEM},
                {"role": "user", "content": user}]
        for model in self._models():
            try:
                raw = self._chat_text(model, msgs, max_tokens=24,
                                      fmt=INTENT_SCHEMA)
                data = json.loads(raw or "{}")
                verdict = data.get("verdict")
                return verdict if verdict in ("yes", "no", "unrelated") else None
            except Exception as e:
                if self.verbose:
                    print(f"[watcher] classify {model} failed: {type(e).__name__}")
        return None
