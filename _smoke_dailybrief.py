#!/usr/bin/env python3
"""Unit test for the dailybrief tool extension (no live pipeline needed).

Uses a temporary Manager + a fake host so nothing touches the running loop.
Weather needs the network for the live path; offline the weather field is None
and the assertions on the rest still hold.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from sparkext import Manager

events = []


def main():
    data_root = tempfile.mkdtemp(prefix="sparkext_dailybrief_")
    mgr = Manager(
        root=os.path.join(ROOT, "extensions"),
        data_root=data_root,
        host={"emit": lambda k, d: events.append((k, d))},
        emit=lambda k, d: events.append((k, d)),
    )
    mgr.load_all(force=True)
    ext = mgr.extensions.get("dailybrief")
    assert ext and ext.active, f"dailybrief not active: {ext and ext.error}"
    assert "network" in (ext.scopes or []), ext.scopes
    decls = ext.hooks["tools"](ext.ctx)
    fn = decls[0]["fn"]
    print("tool:", decls[0]["name"], "-", decls[0]["description"][:70], "...")

    # default brief (no args) must always succeed and carry the clock fields
    res = fn({}, ext.ctx)
    assert res.get("ok") is True, res
    d = res["data"]
    for k in ("time", "date", "task_count", "tasks", "weather_city",
              "greeting"):
        assert k in d, (k, d)
    assert isinstance(d["task_count"], int), d
    assert isinstance(d["tasks"], list), d
    print("  brief (default) ->", {k: d[k] for k in
          ("greeting", "time", "date", "task_count", "weather_city")})
    print("  weather ->", d["weather"])

    # optional city override is honored
    res2 = fn({"city": "Beijing"}, ext.ctx)
    assert res2.get("ok") is True, res2
    assert res2["data"]["weather_city"] == "Beijing", res2["data"]

    if d["weather"] is not None:
        w = d["weather"]
        for k in ("city", "temperature_c", "conditions"):
            assert k in w, (k, w)
        assert isinstance(w["temperature_c"], int), w
        print("\nOK: dailybrief contract verified (live weather)")
    else:
        print("\nOK: dailybrief contract verified (offline: weather omitted)")


if __name__ == "__main__":
    main()
