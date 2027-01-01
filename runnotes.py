"""Name a finished run on Garmin after its session, and write what the session was in its notes.

Only a run that followed one of this app's workouts is touched, which its own file says. Garmin's automatic name ("Cork Running") is
replaced and an empty notes box is filled; a name or note the athlete wrote is never changed. Each run is done once.
The target paces and the laps come from the run's file, so they are what the watch really asked for, not what the plan says by now.
Anyone who can see the run can read its notes, so nothing about sleep, heart rate variability, illness or pain goes in them, and it is
off for a runner under 18.
"""
import datetime as dt
import json
import os
import re

import db
import engine
import garmin
import push
import youth
from assess import MI, ZONES
from log import log

DAYS_BACK = 2           # a run is looked at for this many days, so one that fails is tried again but old history is left alone
KEEP = 60               # how many finished runs are remembered
EASED_MIN = 0.01        # a target less than this below the plan's is rounding, not easing


def read(path):
    """What the watch followed and did: {"name", "steps": {index: {"lo", "hi"}}, "laps": [{"step", "s", "m"}]} from a run's FIT file."""
    import fitdecode
    out = {"name": "", "steps": {}, "laps": []}
    with fitdecode.FitReader(path) as f:
        for m in f:
            if not isinstance(m, fitdecode.FitDataMessage) or m.name not in ("workout", "workout_step", "lap"):
                continue
            v = {x.name: x.value for x in m.fields if x.value is not None}
            if m.name == "workout":
                out["name"] = str(v.get("wkt_name") or "")
            elif m.name == "lap":
                if v.get("intensity") == "active" and v.get("total_timer_time") and v.get("total_distance"):
                    out["laps"].append({"step": v.get("wkt_step_index"), "s": v["total_timer_time"], "m": v["total_distance"]})
            elif v.get("intensity") == "active" and v.get("target_type") in ("speed", "speed_lap"):
                lo = v.get("custom_target_speed_low") or (v.get("custom_target_value_low") or 0) / 1000
                hi = v.get("custom_target_speed_high") or (v.get("custom_target_value_high") or 0) / 1000
                if lo and hi:
                    out["steps"][v.get("message_index")] = {"lo": lo, "hi": hi}
    return out


def _pace(v, units):
    s = round((MI if units == "mi" else 1000) / v)
    return f"{s // 60}:{s % 60:02d}"


def followed(name, *days):
    """The day whose session the watch's workout name belongs to, or None. The watch may have cut the name short."""
    if not name.startswith(push.PREFIX):
        return None
    name = name[len(push.PREFIX):]
    return next((d for d in days if d.get("label") and name.startswith(d["label"][:20])), None)


def notes(day, tp, f, units, weather=None):
    """The notes for one finished run."""
    what = re.sub(r" \([^()]*/(?:mi|km)\)", "", engine.describe(day, tp, units))
    out = [f"Session: {what}.", f"Purpose: {engine.purpose({'type': day.get('type'), 'label': day['label']})}"]
    if f["steps"]:
        i, t = next(iter(f["steps"].items()))
        line = f"Target: {_pace(t['hi'], units)}-{_pace(t['lo'], units)}/{units}"
        zone = next((s[3] if s[0] in ("r", "rd") else s[2] for s in day["steps"] if s[0] in ("r", "rd") or (s[0] == "d" and s[2] in engine.QUALITY)), None)
        eased = 1 - (t["lo"] + t["hi"]) / (tp * sum(ZONES[zone])) if zone and tp else 0
        if eased >= EASED_MIN:
            line += f", eased {eased:.1%} for the {weather}" if weather else f", eased {eased:.1%} on the day"
        out.append(line + ".")
        laps = [x for x in f["laps"] if x["step"] == i]
        full = max((x["m"] for x in laps), default=0)
        laps = [x for x in laps if x["m"] > full * 0.2]          # a lap pressed by accident is not a repeat
        if laps:
            reps = any(s[0] in ("r", "rd") for s in day["steps"])
            out.append(f"{'Repeats' if reps else 'Splits'}: {', '.join(_pace(x['m'] / x['s'], units) for x in laps)} /{units}.")
    return "\n".join(out)[:1900]


def _weather(adj):
    """"wind", "heat" or "wind and heat" when the weather is all that eased the day; None otherwise, so no health reason is ever hinted at."""
    wind, heat_ = (adj.get("wind") or 0) / 100, ((adj.get("heat") or {}).get("pct") or 0) / 100
    if not adj.get("slow") or abs(adj["slow"] - wind - heat_) > 0.0015:
        return None
    return " and ".join(n for n, v in (("wind", wind), ("heat", heat_)) if v >= 0.005) or None


def automatic(a):
    """Is this activity's name one Garmin made up itself?"""
    name, loc = (a.get("activityName") or "").strip(), (a.get("locationName") or "").strip()
    kinds = ("Run", "Running", "Trail Running", "Trail Run", "Street Running", "Track Running", "Treadmill Running")
    return not name or name in kinds or (bool(loc) and name in [f"{loc} {k}" for k in kinds]) or name.startswith(push.PREFIX)


def sync(c, today=None):
    """Name and describe the last days' finished runs. Returns how many were changed."""
    if not c.get("name_runs") or youth.limits(c):
        return 0
    today, n = today or dt.date.today(), 0
    done = db.get("named_runs") or []
    for r in db.rows("SELECT id,date FROM activities WHERE sport='running' AND date>=? ORDER BY date", ((today - dt.timedelta(days=DAYS_BACK)).isoformat(),)):
        path = os.path.join(garmin.FIT_DIR, f"{r['id']}.fit")
        if r["id"] in done or not os.path.exists(path):
            continue
        try:
            n += _one(r, path, c)
        except garmin.GaveUp:
            raise
        except Exception as e:          # left off the list, so the next sync tries again
            log.warning("Could not name run %s on Garmin (%s); trying again next time", r["id"], type(e).__name__)
            continue
        done = (done + [r["id"]])[-KEEP:]
        db.put("named_runs", done)
    return n


def _one(r, path, c):
    p = db.rows("SELECT * FROM plan WHERE date=?", (r["date"],))
    d = dt.date.fromisoformat(r["date"])
    wk = db.rows("SELECT tp FROM weeks WHERE monday=?", ((d - dt.timedelta(days=d.weekday())).isoformat(),))
    if not p or not p[0]["steps"] or not wk:
        return 0
    adj = json.loads(p[0]["adjust"]) if p[0]["adjust"] else {}
    planned = dict(p[0], steps=json.loads(p[0]["steps"]))
    f = read(path)
    eased = engine.as_run(planned, adj)
    day = followed(f["name"], planned) if eased is planned else followed(f["name"], eased, planned)
    if not day:
        return 0
    if day is eased and eased is not planned:
        day = dict(day, label="Easy")                     # "Easy (was Threshold)" would hint at why
    g = garmin.client()
    a = garmin.call(f"read run {r['id']}", g.get_activity, r["id"]) or {}
    changed = 0
    if automatic(a):
        garmin.call(f"name run {r['id']}", g.set_activity_name, r["id"], engine.title(day, c["units"], ": "))
        changed = 1
    if not (a.get("description") or "").strip():
        garmin.call(f"describe run {r['id']}", g.set_activity_description, r["id"], notes(day, wk[0]["tp"], f, c["units"], _weather(adj)))
        changed = 1
    if changed:
        log.info("Run on %s named on Garmin: %s", r["date"], engine.title(day, c["units"], ": "))
    return changed
