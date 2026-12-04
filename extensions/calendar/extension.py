"""Calendar — pure tool extension (READ-ONLY).

Exposes ONE tool: `calendar`. It reads events from the Mac local calendars
(Calendar.app -> EventKit) and returns them as RESULT DATA. It does NOT speak,
does NOT create or modify anything, and does NOT consume the turn.

  - `range`: "today" | "tomorrow" | "week"   (default "today")
  - `query`: optional substring to filter titles/locations

How: AppleScript cannot enumerate events; Calendar.app is scriptable only via
JXA (JavaScript for Automation). We run a tiny JXA program with osascript -l JavaScript.

Permissions: the first call triggers a macOS TCC prompt. Deny it and the tool
just returns {ok:false} forever - it never breaks the pipeline.

Contract: a tool returns a dict. `data` is the structured result.
"""
import datetime
import json
import subprocess

JXA = r"""
function run(argv) {
  const startISO = argv[0], endISO = argv[1];
  const allowRaw = (argv[2] || "").trim();
  const allow = allowRaw ? allowRaw.split(",").map(s => s.trim().toLowerCase()) : null;
  const start = new Date(startISO), end = new Date(endISO);
  const app = Application("Calendar");
  const out = [];
  const cals = app.calendars();
  for (let i = 0; i < cals.length; i++) {
    const cal = cals[i];
    let calName = "";
    try { calName = cal.name(); } catch (e) { continue; }
    if (allow && allow.indexOf(String(calName).toLowerCase()) === -1) continue;
    let evs = [];
    try { evs = cal.eventsWhoseStartDateIsGreaterThanOrEqualTo(start); } catch (e) { continue; }
    for (let j = 0; j < evs.length; j++) {
      const ev = evs[j];
      let s, e2, sum, loc, allDay, cal2;
      try { s = ev.startDate(); } catch (err) { continue; }
      if (!s || s >= end) continue;
      try { e2 = ev.endDate(); } catch (err) { e2 = null; }
      try { sum = ev.summary(); } catch (err) { sum = ""; }
      try { loc = ev.location(); } catch (err) { loc = ""; }
      try { allDay = ev.alldayEvent(); } catch (err) { allDay = false; }
      try { cal2 = ev.calendar().name(); } catch (err) { cal2 = calName; }
      out.push({ start: s.toISOString(), end: e2 ? e2.toISOString() : null,
                 title: sum || "(untitled)", location: loc || "",
                 all_day: !!allDay, calendar: cal2 });
    }
  }
  out.sort((a, b) => String(a.start).localeCompare(String(b.start)));
  return JSON.stringify(out);
}
"""


def _bounds(rng):
    now = datetime.datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if rng == "tomorrow":
        return today + datetime.timedelta(days=1), today + datetime.timedelta(days=2)
    if rng == "week":
        return today, today + datetime.timedelta(days=7)
    return today, today + datetime.timedelta(days=1)


def setup(ctx):
    ctx.log("calendar ready (read-only)")
    cfg = ctx.config or {}
    try:
        timeout = float(cfg.get("timeout", 25))
    except (TypeError, ValueError):
        timeout = 25.0
    try:
        max_events = int(cfg.get("max_events", 12))
    except (TypeError, ValueError):
        max_events = 12
    cals = cfg.get("calendars") or []
    if isinstance(cals, str):
        cals = [c.strip() for c in cals.split(",") if c.strip()]
    allow = ",".join(cals)

    def _read(rng):
        start, end = _bounds(rng)
        args = [start.strftime("%Y-%m-%dT%H:%M:%S"),
                end.strftime("%Y-%m-%dT%H:%M:%S"), allow]
        proc = subprocess.run(["osascript", "-l", "JavaScript", "-e", JXA] + args,
                              capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            return None, (err[-1] if err else "osascript exit %d" % proc.returncode)
        raw = (proc.stdout or "").strip()
        try:
            return json.loads(raw or "[]"), None
        except Exception:
            return None, "unparseable calendar output"

    def do_calendar(args, ctx):
        rng = (args.get("range") or "today").strip().lower()
        if rng not in ("today", "tomorrow", "week"):
            rng = "today"
        query = (args.get("query") or "").strip().lower()
        try:
            events, err = _read(rng)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "calendar read timed out"}
        except Exception as e:
            return {"ok": False, "error": "calendar read failed: " + type(e).__name__}
        if err:
            return {"ok": False, "error": err}
        if query:
            events = [e for e in events
                      if query in (e.get("title") or "").lower()
                      or query in (e.get("location") or "").lower()]
        total = len(events)
        events = events[:max_events]
        simplified = []
        for e in events:
            st = e.get("start") or ""
            try:
                d = datetime.datetime.fromisoformat(st.replace("Z", "+00:00")).astimezone()
                tstr = d.strftime("%H:%M")
                dstr = d.strftime("%Y-%m-%d")
            except Exception:
                tstr, dstr = "", ""
            simplified.append({"title": e.get("title"),
                               "time": "all-day" if e.get("all_day") else tstr,
                               "date": dstr,
                               "location": e.get("location") or "",
                               "calendar": e.get("calendar") or ""})
        return {"ok": True, "data": {"range": rng, "count": total,
                                     "shown": len(simplified),
                                     "events": simplified,
                                     "source": "macOS Calendar (EventKit via JXA)"}}

    def tools(ctx):
        return [{"name": "calendar",
                 "description": ("Read the user calendar events (read-only). "
                                 "`range` is today, tomorrow, or week; `query` "
                                 "optionally filters by a word in the title or "
                                 "location. Returns titles, times, and calendars. "
                                 "Never creates events."),
                 "args": {"range": {"type": "string", "required": False},
                          "query": {"type": "string", "required": False}},
                 "fn": do_calendar}]

    return {"tools": tools}
