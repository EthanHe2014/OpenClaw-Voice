# WATCHER contract — the skill-router

Status: implemented v1.0 — native tool calling, three-phase local handler,
fast path, context window, model fallback all shipped.
Author: Spark + Ethan.

> **Reality check (2026-12):** router is `qwen2.5:3b` via Ollama, 8192 ctx.
> Model is asked for `tool_calls`, not a JSON blob — robust against the
> truncated-JSON failure that killed the 7b variant. Fallback model kicks in
> only when the primary errors outright.

## The idea

The watcher (a small LLM) sees the STT transcript and decides what should happen.
It emits a **route** and never runs a skill itself (a deterministic runner does),
but it **may finish the turn**: when its route fully covers the request, the
spoken line comes from the local model and OpenClaw is skipped entirely.

```
STT ─► WATCHER (one tool-calling call) ─┬─► fully covered ─► speak it (no agent)
                                        └─► needs more ─► RUNNER ─► OpenClaw ─► TTS
```

Hard rule: **the watcher can degrade to OpenClaw at any point.** If it is unsure,
the output is unparseable, confidence is low, or nothing produced a reply, it
emits a plain passthrough and the system behaves exactly like before. Never worse
than current.

## Latency model (why it is shaped this way)

Measured on this machine (M1, `qwen2.5:7b` fully offloaded to Metal, 29/29
layers): **prompt processing is free, generation is everything.** Prefill of a
~2k-token prompt costs ~0.08s; decode runs at ~12 tok/s, so every token the model
writes costs ~83ms of wall clock. A turn is therefore priced almost entirely by
*how many tokens the model is asked to emit*, not by how big its prompt is.

Three consequences drive the current design:

1. **Tool calling, not a hand-written JSON document.** The model answers with
   `tool_calls` instead of emitting a JSON object, which costs ~20 output tokens
   instead of ~40 for the same decision. Measured: 1.9s vs 3.3s per route, at
   higher accuracy (20/20 on a 20-utterance corpus).
2. **A skill that already knows the answer speaks it.** `speak` on a tool result
   plus the `fast` opt-in removes the composer call from the turn entirely —
   one model call instead of two (~2.1s instead of ~4s).
3. **A raised context window is free.** 8192 costs nothing at these prompt
   sizes and stops Ollama's 4096 default from truncating catalog + history.

## Local handler — three phases, never a template

The local model is not a router that also writes answers. Writing the words
*before* the skills run forces it to guess, and any example reply becomes a
template a small model parrots. So the turn has three phases:

```
1. ROUTE    decide which skills + args (tool calls), and whether the skills can
            FULLY cover the request. No prose is written here, ever.
2. RUN      the deterministic runner executes the skills.
3. SPEAK    either the tool's own `speak` line (fast path, no model call), or the
            local model phrases the REAL output it was just given.
```

Compose only runs when the skills actually produced a result. It receives the
actual data, so it cannot invent a number. If compose returns nothing, the turn
falls back to OpenClaw — never silence.

**Fast path.** A tool whose answer is fully determined by itself (a computed
number, the clock, a dice roll, the weather it just fetched) returns `speak` and
declares `fast: true`. When every action in a route is `fast`, succeeded, and is
not awaiting confirmation, the runner sets `fast_speech` and the bridge speaks
that verbatim — the composer is skipped. This is what keeps simple turns at one
model call. It is strictly opt-in: a skill that cannot ground its own sentence
must not take it.

**Asking.** When a required arg is unknown the tool refuses with
`missing_args`; the local model then asks for exactly that, in its own words:

> user: "play qqzzxx" (nothing on NetEase by that name) → `ncsearch` finds no
> real match → the tool returns `ok: false` → the user is told it couldn't find
> it, instead of hearing unrelated music.

Music `target` is **free text**: it carries whatever the user actually said,
including a mood ("soft sleeping music", "chill lofi", "relaxing piano").
`ncplay` resolves it through NetEase search, so the router must copy the words
rather than invent a title. `target: "liked"` is only for "my liked songs";
"play some music" arrives with no target and the tool defaults to liked songs.

An unrecognizable request must never be reported as playing: `ncplay` blocks
until mpv confirms a real track title and exits non-zero otherwise, and the tool
surfaces that as `ok: false`.

**Escalation.** The model signals "part of this is beyond the skills" by calling
the sentinel tool `needs_agent` (which takes no arguments and is never executed).
Any real skills in the same turn still run, so the agent receives their output.
A turn ends locally only when `needs_agent` was NOT called.

Safety: a route whose skills reported a *hard* failure never composes, even if
it was otherwise fully covered — the agent gets the turn so the user is told the
truth. `missing_args` alone does not block, because that case *is* the question.
Any exception degrades to passthrough.

History turns are passed to the model **explicitly labelled** as past context. A
small model otherwise treats unlabelled prior user turns as part of the current
request and re-runs their skills (observed: actions accumulating across turns).

## Document 1 — ROUTE (watcher -> runner)

```json
{
  "v": 1,
  "id": "r-0f3a9c",
  "ts": "2026-10-11T16:10:02+08:00",
  "transcript": "what's 47 times 89 and remind me to stretch in 20 minutes",
  "locale": "en-US",
  "tz": "Asia/Shanghai",
  "intent": "mixed",
  "confidence": 0.93,
  "actions": [
    {
      "skill": "calculator",
      "skill_version": ">=0.1",
      "args": { "expr": "47*89" },
      "depends_on": null,
      "critical": false,
      "confirm": false,
      "on_error": "skip",
      "timeout_ms": 3000,
      "speak_hint": null
    },
    {
      "skill": "reminder",
      "skill_version": ">=0.1",
      "args": { "content": "stretch", "when": "2026-10-11 16:30" },
      "depends_on": null,
      "critical": false,
      "confirm": false,
      "on_error": "ask",
      "timeout_ms": 3000,
      "speak_hint": null
    }
  ],
  "chat": true,
  "clarify": null,
  "notes": "two independent intents; neither needs agent reasoning",
  "context_used": []
}
```

### Envelope fields

| Field | Meaning |
|---|---|
| `v` | schema version (the runner refuses unknown majors) |
| `id` | unique id; used for dedup + correlating the result |
| `ts`, `tz`, `locale` | when + how to parse relative times ("in 20 min", "tomorrow") |
| `transcript` | the exact words, kept for OpenClaw and the log |
| `intent` | `skill` \| `chat` \| `mixed` \| `clarify` \| `noop` |
| `confidence` | 0–1; below threshold ⇒ runner treats it as `chat` (passthrough) |
| `actions` | ordered list (see below). Empty ⇒ pure chat |
| `chat` | true ⇒ also forward to OpenClaw (it may still write prose / run un-ported skills) |
| `clarify` | if set, the question to ask the user instead of acting |
| `notes` | freeform reasoning, for the log only — OpenClaw may read it |
| `context_used` | which recent turns were needed (audit trail for pronoun resolution) |

### Action fields

| Field | Meaning |
|---|---|
| `skill` | extension id from its manifest |
| `skill_version` | optional constraint (`>=0.1`) |
| `args` | typed arguments (see below) |
| `missing` | required args the model could not infer ⇒ runner asks, does not guess |
| `depends_on` | index of a prior action whose output feeds this one (chaining) |
| `critical` | if true, its failure aborts the whole route |
| `confirm` | true ⇒ runner must get a "yes" before executing (destructive ops) |
| `on_error` | `skip` \| `ask` \| `abort` — what to do if the skill fails |
| `timeout_ms` | per-action budget |
| `speak_hint` | optional phrasal steer for TTS |

### Design aspects covered

1. **Multi-intent** — `actions[]` is ordered and may hold several skills from one
   utterance ("what's the weather, and remind me…").
2. **Chaining / dependencies** — `depends_on` lets a later action consume an
   earlier result (e.g. "get my next event, then text me the address"). The
   runner is implemented: an action with `depends_on: N` (an *earlier* index)
   receives the prior action's `data` dict merged into its args (the action's own
   args win on collision). If the referenced action failed or the index is not an
   earlier action, the dependent action is skipped with `dependency_failed`.
   Covered by `tests/test_registry.py` (chaining section).
3. **Typed args** — the runner validates against each extension's arg schema:
   `string` / `number` / `bool` / `enum` / `date` / `duration`, coercing numeric
   strings and rejecting clearly-wrong or missing args (`invalid_args` /
   `missing_args`, reported with the offending arg name). A declared `date` arg
   is additionally **resolved** by the runner from the model's literal phrase to
   an absolute local value (`sparkext/dates.py`: `mode` `datetime`/`date`/`time`,
   relative + weekday + clock phrases, offline and deterministic), so the skill
   stays dumb. The skills that take a time (timer, reminder) parse the phrase
   themselves, deterministically and offline, using their own clock — the model
   hands them the literal phrase.
4. **Missing / ambiguous args** — never invent. `missing[]` ⇒ runner asks the
   user; or `intent:"clarify"` if the whole request is ambiguous.
5. **Pronoun / context** — "turn *it* down" needs history. The watcher gets the
   last N turns (N=6); `context_used` records what it leaned on. Implemented: the
   bridge owns a bounded `TurnBuffer` (stdlib `deque`, size 6) and passes its
   contents to `watcher.route(..., history=...)` on every turn, so pronouns and
   ellipsis ("do it again") resolve across live turns. The buffer records the
   utterance *after* routing, so the current turn is never duplicated into its
   own history; it dedups a repeated utterance and never raises into the loop
   (empty buffer => exactly the pre-context behaviour). The prompt tells the
   router to use history only to resolve references, never to re-run a previous
   request. Covered by `tests/test_watcher.py` (TurnBuffer) and
   `tests/test_bridge.py` (bridge feeds history).
6. **Safety** — destructive skills carry `confirm:true`; runner gates on the next
   utterance being a yes. Implemented in `sparkext/bridge.py`: when a route is
   blocked, the bridge stashes it and, on the NEXT utterance, classifies a short
   reply deterministically (`yes`/`no`/other). Yes re-runs just the blocked
   actions under a fresh route id (`-confirmed`, so dedup does not suppress them);
   no drops them; anything else drops the pending route and is handled normally.
   Covered by `tests/test_bridge.py` (confirm-gate section). Scope checks from the
   manifest still apply.
7. **Idempotency** — `id` lets the runner ignore a repeated route (e.g. a retried
   hook) so a reminder is never created twice.
8. **Error taxonomy** — `unknown_skill`, `bad_args`, `missing_args`, `skill_error`,
   `timeout`. Each maps to an `on_error` behavior.
9. **Budgets** — `confidence` threshold + per-action `timeout_ms` keep worst-case
   latency bounded; the watcher itself gets a hard wall-clock cap.
10. **Fallback = passthrough** — any failure path ends as `intent:"chat"`, i.e.
    today's behavior. This is the invariant that makes it safe to ship early.
11. **Native tool calling** — the watcher sends each skill as a function
    definition and reads `tool_calls` back. A model that answers with a JSON
    body instead (no tool support) is parsed against the legacy `ROUTE_SCHEMA`,
    so older or backup models route exactly as they used to. Covered by
    `tests/test_watcher.py` (native tool calling section).
12. **Model fallback** — the router tries the primary model then each configured
    backup (`watcher_backup_models`) if a call errors (model missing, timeout,
    bad JSON), and only degrades to passthrough if *all* models fail. Success
    path is unchanged (`_models()` returns just the primary with no backups).
    Covered by `tests/test_watcher.py` (model fallback section).
13. **Observability** — every route is appended to a log so you can see *why* a
    skill fired, and tune the few-shot examples.

## Document 2 — RESULT (runner -> OpenClaw)

What actually reaches OpenClaw is **the original words + a note + tool output**:

```json
{
  "v": 1,
  "id": "r-0f3a9c",
  "user_text": "what's 47 times 89 and remind me to stretch in 20 minutes",
  "results": [
    { "skill": "calculator", "ok": true, "speak": "4183", "data": {"value": 4183}, "ms": 11 },
    { "skill": "reminder",   "ok": true, "speak": null, "data": {"task_id": 42}, "ms": 8 }
  ],
  "handled": ["calculator", "reminder"],
  "forward_to_agent": true,
  "agent_note": "The watcher already ran: calculator (result 4183) and reminder (scheduled for 16:30). Do NOT recompute or re-create these. Compose ONE short spoken reply. If the user asked something else too, handle that normally.",
  "needs_confirmation": false
}
```

### What OpenClaw receives (rendered)

```
what's 47 times 89 and remind me to stretch in 20 minutes

[WATCHER] already handled: calculator -> 4183; reminder -> scheduled 16:30.
Do NOT redo these. Compose a short spoken reply, and handle anything else.
```

So OpenClaw:
- stops carrying the giant skill prompt,
- is told exactly what **not** to redo,
- gets the **tool output** to weave into prose,
- still handles any skill you haven't ported yet.

### Result fields

| Field | Meaning |
|---|---|
| `handled[]` | skill ids that already ran (the "don't redo" list) |
| `results[]` | per-skill outcome: `ok`, `speak` (verbatim if the skill wants to be read), `data` (structured), `ms` |
| `forward_to_agent` | false ⇒ watcher's `speak` is read directly, skip the agent (fast path) |
| `agent_note` | the instruction to the agent (the "taken care of, don't redo" note) |
| `needs_confirmation` | true ⇒ runner is waiting on a yes/no before acting |

## Fast path (opt-in per skill)

If **every** action in a route ran a skill that opted into the fast path
(`fast: true` in its tool decl), all of them succeeded, nothing is pending
confirmation, and the route asked for **no prose** (`chat:false`), the runner
sets `fast_path:true` and returns `fast_speech` — the concatenation of the
skills' own `speak` strings. The voice loop then speaks that directly and skips
the agent round-trip entirely (saves a full agent call for trivia like
"what time is it").

The gate is strict on purpose: a single non-`fast` action, a failure, a pending
confirmation, or `chat:true` keeps `forward_to_agent:true`, so the default
behaviour is unchanged until a skill explicitly opts in. Covered by
`tests/test_registry.py` (fast-path section). This is question 3 answered:
**opt-in per skill**, not global.

## Open questions to settle

1. **Brain:** local 7–8B (private, needs install) vs gateway flash (robust, ships
   your speech). My lean: local, with constrained decoding. Resolved enough: the
   router is local Ollama (`watcher_model`, default `qwen2.5:7b`) with an optional
   `watcher_backup_models` list tried in order if the primary errors; if every
   model errors the route degrades to a plain passthrough (the safe invariant).
2. **History window** for pronoun resolution — how many turns does the watcher see?
   Settled: 6 (the bridge's `TurnBuffer` default), tunable via `history_size`.
3. **Fast path** on by default, or opt-in per skill? Settled: **opt-in per skill**
   (`fast: true` in the tool decl). The runner sets `fast_path`/`fast_speech`
   only when every action is a `fast` skill, all succeeded, none pending
   confirmation, and `chat:false`; otherwise the agent still phrases the reply.
4. **Confidence threshold** — 0.7? Tune with the route log.
