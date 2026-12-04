# Spark Extensions — framework design

Status: v1.1 (22 extensions live; fast path, arg schemas, skills panel, ambient prompt hooks shipped).
Author: Spark + Ethan.

## Why

Spark started as a voice loop (`spark_web.py`) plus a reminder engine
(`sparktasks/`). Adding a capability meant editing those files — surgery every
time. OpenMemo was bolted on. Now every capability is a **drop-in folder**, and
the core stays untouched.

Goal: add a feature by creating `extensions/<name>/` with two files. No edits to
core. Enable/disable without restarting the pipeline.

## The pipeline (where extensions hook)

```
  mic ──► wakeword ──► STT ──►[on_transcript]──► watcher (qwen2.5:3b)
                                                    │
                                       tool_calls ──┤
                                                    ▼
                                          bridge: run actions
                                          ├─ success → [fast path] speak directly
                                          └─ miss/ambiguous → agent (OpenClaw hook)
                                                    │
                                              [on_reply] ──► speaker ──►[on_speak]
                                                    │
                              dashboard events ◄──[ctx.emit]   HTTP routes ◄──[ctx.register_route]
```

Extension-owned hook points in `[brackets]`; the registry calls them at those
moments. An extension declares which ones it wants in its manifest.

## Extension = a folder

```
extensions/
  clock/
    extension.json     # manifest: identity, scopes, hooks, config
    extension.py       # code: one setup(ctx) function
  weather/
    extension.json
    extension.py
```

### `extension.json`

```json
{
  "id": "clock",
  "name": "Clock & Time",
  "version": "0.2.0",
  "description": "Reports the current time and date as tool output for the agent to speak.",
  "author": "Ethan",
  "entry": "extension.py",
  "enabled": true,
  "scopes": ["log"],
  "hooks": ["tools"],
  "config": { "timezone": "Asia/Shanghai" }
}
```

Fields the registry enforces:

| field | required | notes |
|---|---|---|
| `id` | yes | must match the folder name; duplicate ids refuse to load |
| `name` | yes | shown in the dashboard skills panel |
| `version` | yes | semver-ish string, shown in `/skills` |
| `description` | yes | one line; the model never sees it, humans do |
| `entry` | yes | python file inside the folder |
| `enabled` | no | default `true` |
| `scopes` | yes | `log`, `net`, `fs`, `mac`, `audio`, `mic` — capability budget |
| `hooks` | yes | subset of `tools`, `on_transcript`, `on_reply`, `on_speak`, `routes` |
| `config` | no | per-extension settings, overridable from `spark_config.json` |

### `extension.py` — the `setup(ctx)` contract

```python
def setup(ctx):
    ctx.register_tool(
        name="clock",
        description="Get the current time and date.",
        params={"type": "object", "properties": {}},
        handler=run,
        fast=True,            # sentence is fully determined by the data
    )
```

`ctx` gives you: `register_tool`, `register_route`, `emit` (dashboard event),
`log`, `config`, and `paths`.

## Tools, not chat

The single most important rule. A tool:

- takes typed args, returns `{"ok": true, "data": {...}}`
- **never** asks the user a question
- **never** consumes a conversation turn
- **never** speaks unless it declares `fast: true`

The model sees only the tool name, description, and JSON schema — so the
description has to be written for a router, not for a human reading docs.

### Arg schemas (shipped)

The registry validates every arg before the handler runs:

| type | accepts | example |
|---|---|---|
| `string` | str | `"kitchen"` |
| `number` | int/float or numeric string | `"5"` → `5` |
| `enum` | one of `values` | `"today"` |
| `date` | relative phrase or ISO date, resolved by the runner | `"tomorrow"` |
| `duration` | number + unit, normalized to seconds | `"5 min"` |

A bad arg is a **route failure**, surfaced on the dashboard and in
`voice_routes.jsonl` — never a silent no-op.

## Fast path

A tool normally returns `data` and lets the composer model phrase the reply.
When the tool's own output fully determines the sentence — a computed value, the
clock, a dice roll, weather it just fetched — it returns `speak` alongside `data`
and declares `"fast": True`.

```python
return {"ok": True, "data": {"expr": expr, "value": value},
        "speak": f"That's {value}."}
```

When every action in a route is `fast` and succeeded, the runner speaks those
lines directly and **the composer model call is skipped**, cutting one of the two
model round-trips out of the turn (~2s instead of ~4s, measured).

The rule that keeps it safe: only take the fast path when the sentence is fully
determined by data the tool holds. A tool that would have to *interpret*
(translation nuance, a summary, anything judgemental) must return `data` only,
so the composer writes it from the real result.

## Scopes are the security model

| scope | grants |
|---|---|
| `log` | write to the dashboard event feed and route log |
| `net` | outbound HTTP (weather, search, mail) |
| `fs` | read/write inside the project dir |
| `mac` | `osascript`, `screencapture`, `pmset` — the OS surface |
| `audio` | play sounds, control output volume |
| `mic` | **never granted to extensions** — the loop owns it |

An extension that declares a scope it never uses should lose it. An extension
that needs `mic` shouldn't exist.

## Failure visibility (shipped)

A skill failure produces a dashboard event **and** a `voice_routes.jsonl` record
with `ok: false` and the reason. The user sees "that didn't work" instead of
silence, and the log is minable for few-shot tuning.

## Hot reload (shipped)

Drop a folder in, and the registry picks it up within one scan cycle — no restart,
no dropped mic.

## Built-in extensions (18)

| id | version | tool | scopes |
|---|---|---|---|
| clock | 0.2.0 | `clock()` | log |
| calculator | 0.2.0 | `calc(expr)` | log |
| timer | 0.1.0 | `timer(duration, label)` | log |
| reminder | 0.1.0 | `reminder(content, when)` | log |
| dailybrief | 0.1.0 | `brief()` | log, net |
| weather | 0.1.0 | `weather(city)` | net |
| music | 0.3.0 | `music(play/stop/volume)` | audio, net |
| volume | 0.1.0 | `sysvolume(set/up/down/mute)` | audio, mac |
| appcontrol | 0.1.0 | `app(open/quit/focus)` | mac |
| screenshot | 0.1.0 | `screenshot(mode, path)` | mac, fs |
| systemstats | 0.1.0 | `stats(disk/battery/mem)` | mac |
| clipboard | 0.1.0 | `clipboard(read/write)` | mac |
| notes | 0.1.0 | `note(add/list/read)` | fs |
| todo | 0.1.0 | `todo(add/list/done)` | fs |
| dice | 0.1.0 | `random(dice/coin/pick)` | log |
| unitconv | 0.1.0 | `convert(value, from, to)` | log |
| translation | 0.1.0 | `translate(text, to)` | log |
| spelling | 0.1.0 | `spell(word)` | mac |

## Non-goals (for now)

- No third-party/sandboxed code execution.
- No marketplace. Local folders first; ClawHub-style sharing later.
- Extensions never own the mic loop or the agent call — they *hook* them.