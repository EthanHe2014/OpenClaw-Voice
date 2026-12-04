"""Daily Brief — pure tool extension.

Exposes ONE tool: `brief`. It assembles a one-shot morning rundown — the time,
the current weather for a configured city, and the pending tasks from Spark's
own task engine — and returns it as RESULT DATA. It does NOT speak and does NOT
consume the turn: the watcher routes to it, OpenClaw phrases the spoken reply
(TTS reads that).

The MODEL interprets language and fills the clean machine args:
  - `city`:   optional place name to override the configured default
              (e.g. "Beijing"). Omitted -> use the extension's config city.

This tool stays dumb: it reads the clock, fetches weather from the keyless
Open-Meteo API (stdlib urllib), and reads the task DB read-only. It is
offline-safe — any network error just omits the weather and the rest is still
returned, so the pipeline never breaks.

The task DB path matches spark_web.py's read_tasks() (SPARKTASKS_DATA_DIR or
<root>/data/openmemo.db); the read is best-effort and failures are swallowed.

Contract: a tool returns a dict. `data` is the structured result; the agent sees
it and writes the words.
"""
import json
import os
import sqlite3
import urllib.parse
import urllib.request

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# WMO weather interpretation codes -> short English phrase (same table as the
# standalone `weather` extension; kept local so this tool has no cross-extension
# dependency and stays a self-contained drop-in folder).
WMO = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "depositing rime fog",
    51: "light drizzle", 53: "moderate drizzle", 55: "dense drizzle",
    56: "light freezing drizzle", 57: "dense freezing drizzle",
    61: "light rain", 63: "moderate rain", 65: "heavy rain",
    66: "light freezing rain", 67: "heavy freezing rain",
    71: "light snow", 73: "moderate snow", 75: "heavy snow",
    77: "snow grains",
    80: "light rain showers", 81: "moderate rain showers",
    82: "violent rain showers",
    85: "light snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with light hail",
    99: "thunderstorm with heavy hail",
}


def _get(url, params, timeout):
    """GET JSON via stdlib urllib. Returns the parsed dict or raises."""
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url + "?" + qs, headers={"User-Agent": "Spark-DailyBrief/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _task_db_path():
    """The scheduler DB, matching spark_web.py / sparktasks.config."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    data_dir = os.environ.get("SPARKTASKS_DATA_DIR", os.path.join(root, "data"))
    return os.path.join(data_dir, "openmemo.db")


def _pending_tasks(limit):
    """Best-effort read of pending tasks (read-only). Never raises."""
    path = _task_db_path()
    if not os.path.exists(path):
        return []
    try:
        conn = sqlite3.connect(path, timeout=2)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT task_id, content, trigger_time, priority FROM tasks "
            "WHERE deleted_at IS NULL AND status = 'pending' "
            "ORDER BY "
            "  CASE priority WHEN 'high' THEN 1 WHEN 'medium' THEN 2 "
            "    WHEN 'low' THEN 3 ELSE 2 END, "
            "  CASE WHEN trigger_time IS NULL THEN 1 ELSE 0 END, "
            "  trigger_time ASC LIMIT ?", (limit,)).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def setup(ctx):
    ctx.log("dailybrief ready")

    cfg = ctx.config or {}
    try:
        timeout = float(cfg.get("timeout", 6))
    except (TypeError, ValueError):
        timeout = 6.0
    try:
        task_limit = int(cfg.get("task_limit", 8))
    except (TypeError, ValueError):
        task_limit = 8
    default_city = (cfg.get("city") or "Shanghai").strip()

    def _weather(city):
        """Return a compact weather dict for `city`, or None on any failure."""
        try:
            geo = _get(GEOCODE_URL, {"name": city, "count": 1,
                                     "language": "en", "format": "json"}, timeout)
            results = geo.get("results") or []
            if not results:
                return None
            r = results[0]
            lat, lon = r.get("latitude"), r.get("longitude")
            if lat is None or lon is None:
                return None
            fc = _get(FORECAST_URL, {
                "latitude": lat, "longitude": lon,
                "current": "temperature_2m,apparent_temperature,weather_code",
                "temperature_unit": "celsius", "timezone": "auto",
            }, timeout)
            cur = fc.get("current") or {}
            temp = cur.get("temperature_2m")
            if temp is None:
                return None
            feels = cur.get("apparent_temperature")
            return {
                "city": r.get("name") or city,
                "temperature_c": round(float(temp)),
                "feels_like_c": (round(float(feels))
                                 if feels is not None else None),
                "conditions": WMO.get(cur.get("weather_code"),
                                      "unknown conditions"),
            }
        except Exception:
            return None

    def do_brief(args, ctx):
        city = (args.get("city") or "").strip() or default_city

        tasks = _pending_tasks(task_limit)
        task_items = []
        for t in tasks:
            item = {"content": (t.get("content") or "").strip()}
            if t.get("trigger_time"):
                item["when"] = t.get("trigger_time")
            if t.get("priority") and t["priority"] != "medium":
                item["priority"] = t["priority"]
            task_items.append(item)

        data = {
            "greeting": _greeting(ctx),
            "time": ctx.now("%H:%M"),
            "date": ctx.now("%A, %B %-d, %Y"),
            "weather": _weather(city),      # None => offline / unknown place
            "weather_city": city,
            "task_count": len(task_items),
            "tasks": task_items,
        }
        return {"ok": True, "data": data}

    def _greeting(ctx):
        h = int(ctx.now("%H"))
        if h < 12:
            return "Good morning"
        if h < 18:
            return "Good afternoon"
        return "Good evening"

    def tools(ctx):
        return [{
            "name": "brief",
            "description": ("Give a morning rundown: the time, today's weather, "
                            "and pending to-do reminders in one pass. Optionally "
                            "pass `city` to override the default weather city."),
            "args": {
                "city": {"type": "string", "required": False},
            },
            "fn": do_brief,
        }]

    return {"tools": tools}
