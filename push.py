"""Keep the Garmin Connect calendar in step with the plan, so the watch always has the coming days.

Each planned run becomes a structured workout scheduled on its date. A day is
only re-sent when its content changes (a replan, a moved session, or today's
pace adjustment). Only workouts this app created are ever deleted.
"""
import contextlib
import datetime as dt
import hashlib
import json
import os
import time

import db
import engine
import garmin
from assess import MI, ZONES
from log import log

RUNNING = {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}
STEP = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4}
NO_TARGET = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
PACE = {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone", "displayOrder": 6}
LAP_PACE = {"workoutTargetTypeId": 13, "workoutTargetTypeKey": "speed.lap", "displayOrder": 13}
HEART = {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": 4}


def easy_hr(c):
    """(low, high) beats a minute for an easy run: 70% to 76% of maximum heart rate (the app's own easy ceiling), or None with no maximum yet."""
    hr = c.get("hrmax") or (db.get("profile") or {}).get("hrmax_observed")
    return (round(0.70 * hr), round(0.76 * hr)) if hr else None


def _target(zone, tp, c, slow):
    if zone == "easy" and c["easy_target"] == "hr":
        band = easy_hr(c)
        return (*band, "hr") if band else None
    if zone is None or (zone in ("easy", "steady") and c["easy_target"] != "pace"):
        return None
    lo, hi = engine.zone_speeds(tp, zone, slow)
    if lo == hi:
        lo, hi = lo * (1 - c["pace_window"]), hi * (1 + c["pace_window"])
    return lo, hi


LAP_SCALE = 10           # Garmin stores a lap pace target ten times larger than it is sent (found by reading the watch file back, January 2027)
DEVICE_CHECK_S = 86400


def lap_pace():
    """Is the pace of a fast part judged on the lap so far (steady) and not on the pace at that instant (which jumps about)?"""
    return bool((db.get("lap_pace") or {}).get("on"))


def _check_lap_pace():
    """Once a day, see whether every running watch on the account takes the newer workout steps. An older one may not understand a lap
    pace target, and a workout goes to all of them, so one older watch keeps the ordinary pace target. If Garmin cannot be read the last answer stands."""
    was = db.get("lap_pace") or {}
    if was.get("refused") or time.time() - was.get("at", 0) < DEVICE_CHECK_S:
        return
    try:
        devices = garmin.call("read watches", garmin.client().get_devices)
    except garmin.GaveUp:
        raise
    except Exception as e:
        log.warning("Could not read which watches are on the account (%s)", type(e).__name__)
        return
    if not isinstance(devices, list):
        return
    watches = [d for d in devices if isinstance(d, dict) and d.get("runningWorkoutCapable", d.get("workoutCapable"))]
    db.put("lap_pace", {"on": bool(watches) and all(d.get("enhancedWorkoutStepCapable") for d in watches), "at": time.time()})


def _leaves(w):
    """Every step of a workout in order, those inside repeats included."""
    return [x for seg in w.get("workoutSegments") or [] for s in seg.get("workoutSteps") or [] for x in (s.get("workoutSteps") or [s])]


def _is_lap(s):
    return (s.get("targetType") or {}).get("workoutTargetTypeKey") == "speed.lap"


def _as_sent(w):
    """The workout as Garmin's upload wants it: lap pace targets scaled down. The plan's own copy always holds true metres a second."""
    w = json.loads(json.dumps(w))
    for s in _leaves(w):
        if _is_lap(s):
            s["targetValueOne"], s["targetValueTwo"] = round(s["targetValueOne"] / LAP_SCALE, 4), round(s["targetValueTwo"] / LAP_SCALE, 4)
    return w


def _lap_pace_wrong(w, back):
    """Did Garmin store a lap pace target that is not the one meant? True if its scaling ever changes, which would put a wild pace on the watch."""
    want, got = [s for s in _leaves(w) if _is_lap(s)], [s for s in _leaves(back) if _is_lap(s)]
    return bool(got) and any(abs((g.get("targetValueOne") or 0) - s["targetValueOne"]) > 0.05 for s, g in zip(want, got, strict=False))


def _step(order, kind, cond, value, target, lap=False):
    cid = 2 if cond == "time" else 3
    s = {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeId": STEP[kind], "stepTypeKey": kind, "displayOrder": STEP[kind]},
         "endCondition": {"conditionTypeId": cid, "conditionTypeKey": cond, "displayOrder": cid, "displayable": True},
         "endConditionValue": round(float(value), 1), "targetType": (HEART if len(target) == 3 else LAP_PACE if lap else PACE) if target else NO_TARGET}
    if target:
        s["targetValueOne"], s["targetValueTwo"] = round(target[0], 3), round(target[1], 3)
    return s


def _repeat(order, n, children):
    return {"type": "RepeatGroupDTO", "stepOrder": order, "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6},
            "numberOfIterations": n, "smartRepeat": False, "endConditionValue": float(n), "workoutSteps": children,
            "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False}}


def workout(day, tp, c, slow=0.0):
    """Garmin workout JSON for one planned day, or None for a rest day."""
    src = day.get("steps")
    if not src:
        return None
    steps, order, secs, lap = [], 0, 0.0, lap_pace()
    if c["easy_target"] == "hr" and not all(s[0] == "d" and s[2] == "easy" for s in src):
        c = {**c, "easy_target": "pace"}                    # the heart rate alert is for easy runs only; a session is run by pace, easy parts included
    easy_v = tp * sum(ZONES["easy"]) / 2
    for i, st in enumerate(src):
        order += 1
        if st[0] == "d":
            _, miles, zone = st
            edge = len(src) > 1 and zone == "easy"
            kind = ("warmup" if i == 0 else "cooldown" if i == len(src) - 1 else "recovery") if edge else "interval"
            steps.append(_step(order, kind, "distance", miles * MI, _target(zone, tp, c, slow), lap and zone not in ("easy", "steady")))
            secs += miles * MI / (tp * sum(ZONES[zone]) / 2 if zone else easy_v)
        elif st[0] == "r":
            _, n, work, zone, rec = st
            steps.append(_repeat(order, n, [_step(order + 1, "interval", "time", work, _target(zone, tp, c, slow), lap),
                                            _step(order + 2, "recovery", "time", rec, None)]))
            order += 2
            secs += n * (work + rec)
        elif st[0] == "strides":
            if st[1] > 1:                                       # 60 s easy jog between strides, none after the last
                steps.append(_repeat(order, st[1] - 1, [_step(order + 1, "interval", "time", 20, None), _step(order + 2, "recovery", "time", 60, None)]))
                order += 3
            steps.append(_step(order, "interval", "time", 20, None))
            secs += st[1] * 20 + (st[1] - 1) * 60
        elif st[0] == "h":
            s = _step(order, "interval", "distance", st[1] * MI, None)
            s["targetType"], s["targetValueOne"], s["targetValueTwo"] = HEART, float(st[2]), float(st[3])
            steps.append(s)
            secs += st[1] * MI / (tp * 0.86)
        elif st[0] == "max":
            steps.append(_step(order, "interval", "distance", st[1], None))
            secs += st[1] / (tp * 1.12)
        elif st[0] == "rest":
            s = _step(order, "recovery", "time", st[1], None)
            s["stepType"] = {"stepTypeId": 5, "stepTypeKey": "rest", "displayOrder": 5}
            steps.append(s)
            secs += st[1]
        elif st[0] == "rd":
            _, n, work_m, zone, rec_m = st
            steps.append(_repeat(order, n, [_step(order + 1, "interval", "distance", work_m, _target(zone, tp, c, slow), lap),
                                            _step(order + 2, "recovery", "distance", rec_m, None)]))
            order += 2
            secs += n * (work_m / (tp * ZONES[zone][0]) + rec_m / easy_v)
    text = engine.describe(day, tp, c["units"], slow)
    if slow:
        text = f"Paces eased {slow:.1%} today for recovery. " + text
    if c["easy_target"] == "hr" and easy_hr(c) and any(s[0] == "d" and s[2] == "easy" for s in src):
        lo, hi = easy_hr(c)
        text += f" Easy running: the watch alerts if heart rate leaves {lo}-{hi} bpm. Slow down when it climbs."
    if day.get("type") in ("Key", "Long"):       # not for easy days: their purpose never changes, and it would send every one of them again
        text += " Purpose: " + engine.purpose({"type": day["type"], "label": day["label"]})
    if day.get("note"):
        text += " " + day["note"]
    return {"workoutName": f"{PREFIX}{engine.title(day, c['units'])}"[:60], "description": text[:1000], "sportType": RUNNING,
            "estimatedDurationInSecs": int(secs), "workoutSegments": [{"segmentOrder": 1, "sportType": RUNNING, "workoutSteps": steps}]}


STRENGTH_SPORT = {"sportTypeId": 5, "sportTypeKey": "strength_training", "displayOrder": 5}
STRENGTH = {
    "Strength A": "Squat or leg press; single-leg deadlift; calf raises (straight and bent knee); side plank. 3 sets of 5-8 controlled reps, well short of failure.",
    "Strength B": "Split squat or step-up; hip thrust; hamstring curl or bridge walk-outs, 3 sets of 5-8 controlled reps, well short of failure. Then plyometrics: "
                  "pogo hops 3 x 20, skipping for height 3 x 20 m, bounding 3 x 20 m, quick and light, full recovery between.",
}


def strength_workout(name):
    if name not in STRENGTH:
        return None
    step = {"type": "ExecutableStepDTO", "stepOrder": 1, "stepType": {"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3},
            "endCondition": {"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1, "displayable": True},
            "targetType": NO_TARGET, "description": STRENGTH[name][:200]}
    return {"workoutName": f"{PREFIX}{name}", "description": STRENGTH[name], "sportType": STRENGTH_SPORT, "estimatedDurationInSecs": 1500,
            "workoutSegments": [{"segmentOrder": 1, "sportType": STRENGTH_SPORT, "workoutSteps": [step]}]}


def planned_workouts(c, days=None, start=None):
    """[(date, Garmin-style workout dict)] for the planned running days from `start` (today) for `days` days (push_days)."""
    start = start or dt.date.today()
    end = start + dt.timedelta(days=int(days or c["push_days"]) - 1)
    tps = {r["monday"]: r["tp"] for r in db.rows("SELECT monday,tp FROM weeks")}
    out = []
    for r in db.rows("SELECT * FROM plan WHERE date>=? AND date<=? ORDER BY date", (start.isoformat(), end.isoformat())):
        d = dt.date.fromisoformat(r["date"])
        tp = tps.get((d - dt.timedelta(days=d.weekday())).isoformat())
        adj = json.loads(r["adjust"]) if r["adjust"] else {}
        day = engine.as_run(dict(r, steps=json.loads(r["steps"]) if r["steps"] else None), adj)
        w = workout(day, tp, c, adj.get("slow", 0.0)) if tp else None
        if w:
            out.append((r["date"], w))
    return out


def _already_gone(e):
    """True if a failed delete means the workout is no longer there (Garmin answers 404), so there is nothing left to delete."""
    return "404" in str(e) or "not found" in str(e).lower() or "NotFound" in type(e).__name__


SEND_WINDOW_S = 86400
MAX_SENDS_PER_DAY = 6      # the most times one day's workout is sent in 24 hours; a plan that keeps changing a day is a fault, not a plan
MAX_SENDS = 80             # the most workouts sent in 24 hours: a full refresh of the watch (24) more than three times over


def _send_allowed(date):
    """May a workout for `date` be sent now? Every send is new on the watch, and a watch does not always drop the ones Garmin deletes, so
    a fault that changes the plan back and forth must not be able to fill it. Over either limit the day keeps what it has on the watch
    and is sent once the 24 hours have passed."""
    now = time.time()
    log_ = {d: [t for t in ts if now - t < SEND_WINDOW_S] for d, ts in (db.get("push_sends") or {}).items()}
    log_ = {d: ts for d, ts in log_.items() if ts}
    if len(log_.get(date, [])) >= MAX_SENDS_PER_DAY:
        log.warning("Garmin calendar: %s has been sent %d times in 24 hours; holding it so the watch is not filled", date, MAX_SENDS_PER_DAY)
        return False
    if sum(map(len, log_.values())) >= MAX_SENDS:
        log.warning("Garmin calendar: %d workouts sent in 24 hours; holding further changes so the watch is not filled", MAX_SENDS)
        return False
    log_.setdefault(date, []).append(now)
    db.put("push_sends", log_)
    return True


def _upsert(date, w, old_id, old_hash, id_col, hash_col, dry_run, counts):
    """Make one calendar entry match `w` (None = nothing should be there). counts = [sent, removed, same]."""
    h = hashlib.sha256(json.dumps(w, sort_keys=True).encode()).hexdigest() if w else None
    if h == old_hash and bool(old_id) == bool(w):    # same content, and an id exactly when something should be there
        counts[2] += 1
        return
    if dry_run:
        counts[0] += bool(w)
        return
    if w and not _send_allowed(date):
        return              # the day keeps its current workout; the hash still differs, so it is sent when allowed
    g = garmin.client()
    if old_id:
        try:
            garmin.call(f"delete workout {old_id}", g.delete_workout, old_id)
            counts[1] += 1
        except garmin.GaveUp:
            raise
        except Exception as e:
            if not _already_gone(e):
                # Still on the calendar. Forgetting it here and sending a new one would put two workouts on the day, so keep the
                # record and try again on the next run.
                log.warning("Could not delete workout %s on %s (%s); leaving the day alone until it can be", old_id, date, type(e).__name__)
                return
        db.run(f"UPDATE plan SET {id_col}=NULL, {hash_col}=NULL WHERE date=?", (date,))  # nosec B608
    if not w:
        return
    try:
        back = garmin.call(f"upload {w['workoutName']}", g.upload_workout, _as_sent(w)) or {}
        wid = back.get("workoutId")
        if not wid:
            raise RuntimeError("no workoutId returned")
        db.run(f"UPDATE plan SET {id_col}=? WHERE date=?", (str(wid), date))   # recorded before scheduling so it is never orphaned  # nosec B608
        if _lap_pace_wrong(w, back):        # never put it on the calendar; the next sync replaces it with an ordinary pace target
            db.put("lap_pace", {"on": False, "refused": True, "at": time.time()})
            log.error("%s: Garmin changed the lap pace targets; going back to ordinary pace targets", date)
            return
        garmin.call(f"schedule {wid} on {date}", g.schedule_workout, wid, date)
        db.run(f"UPDATE plan SET {hash_col}=? WHERE date=?", (h, date))  # nosec B608
        counts[0] += 1
        log.info("Scheduled on %s: %s", date, w["workoutName"])
    except garmin.GaveUp:
        raise
    except Exception as e:
        log.error("%s: sending workout failed: %s", date, type(e).__name__)


def on_calendar(start, end):
    """{(date, workoutId)} of every workout on the Garmin calendar from start to end, or None if Garmin could not be read."""
    g, out = garmin.client(), set()
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        cal = garmin.call(f"read calendar {y}-{m:02d}", g.get_scheduled_workouts, y, m)
        if not isinstance(cal, dict) or not isinstance(cal.get("calendarItems"), list):
            return None
        for it in cal["calendarItems"]:
            if not isinstance(it, dict):
                return None
            if it.get("itemType") != "workout":
                continue
            if it.get("workoutId") is None or not it.get("date"):
                return None     # a shape we do not recognise: better to trust our records than resend everything
            out.add((str(it["date"])[:10], str(it["workoutId"])))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _drop_missing(rows, start, end):
    """Forget the record of any workout that is no longer on the Garmin calendar (deleted in Garmin Connect, or never landed),
    so it is sent again. If the calendar cannot be read, nothing is forgotten."""
    if not any(r["garmin_id"] or r["strength_id"] for r in rows):
        return rows
    try:
        there = on_calendar(start, end)
    except garmin.GaveUp:
        raise
    except Exception as e:
        log.warning("Could not read the Garmin calendar to check it (%s); sending changes only", type(e).__name__)
        return rows
    if there is None:
        log.warning("The Garmin calendar came back in an unexpected shape; sending changes only")
        return rows
    out, missing = [], 0
    for r in rows:
        r = dict(r)
        for id_col, hash_col in (("garmin_id", "pushed_hash"), ("strength_id", "strength_hash")):
            if r[id_col] and (r["date"], str(r[id_col])) not in there:
                missing += 1
                r[hash_col] = None      # different from any real hash, so _upsert replaces it
        out.append(r)
    if missing:
        log.info("Garmin calendar check: %d workout(s) missing, sending again", missing)
    return out


MAX_HELD = 24          # most workouts kept on the Garmin calendar ahead: a run and a strength session each count. Watches refuse a long list [P]
GONE = "removed"       # in a past day's id column once its workout has been taken off Garmin, so the day still reads "Was on your Garmin calendar."
TIDY_PER_RUN = 12      # past workouts deleted in one run, so a long backlog is cleared over several runs and never trips Garmin's rate limit


def tidy_past(dry_run=False, limit=TIDY_PER_RUN):
    """Take workouts for days already gone off Garmin (library and calendar). A done workout has no use on the watch, and a library that
    only grows ends in the watch refusing new ones. Returns how many were removed."""
    today = dt.date.today().isoformat()
    rows = db.rows("SELECT date,garmin_id,strength_id FROM plan WHERE date<? AND ((garmin_id IS NOT NULL AND garmin_id!=?) OR (strength_id IS NOT NULL AND strength_id!=?)) "
                   "ORDER BY date DESC", (today, GONE, GONE))
    n = 0
    for r in rows:
        for id_col in ("garmin_id", "strength_id"):
            wid = r[id_col]
            if not wid or wid == GONE:
                continue
            if n >= limit:
                return n
            if dry_run:
                n += 1
                continue
            try:
                garmin.call(f"delete workout {wid}", garmin.client().delete_workout, wid)
            except garmin.GaveUp:
                raise
            except Exception as e:
                if not _already_gone(e):
                    log.warning("Could not remove the old workout %s (%s); trying again next time", wid, type(e).__name__)
                    continue
            db.run(f"UPDATE plan SET {id_col}=? WHERE date=?", (GONE, r["date"]))  # nosec B608
            n += 1
    return n


PREFIX = "PZ "         # every workout this app makes is named with this, so its own can be told from the athlete's
SWEEP_PER_RUN = 60     # stray workouts deleted in one run; the rest go on the next run


def known_ids():
    """Every Garmin workout id the plan holds (runs and strength), as text."""
    return {str(x) for r in db.rows("SELECT garmin_id, strength_id FROM plan") for x in (r["garmin_id"], r["strength_id"]) if x and x != GONE}


def library():
    """Every workout in the Garmin workout library (paged), or None if it could not be read."""
    g, out = garmin.client(), []
    while True:
        page = garmin.call(f"read workout library from {len(out)}", g.get_workouts, len(out), 100)
        if not isinstance(page, list):
            return None
        out += page
        if len(page) < 100 or len(out) > 5000:
            return out


def sweep_strays(limit=SWEEP_PER_RUN):
    """Delete workouts this app made that the plan no longer knows about. Two pushes at once, a crash between upload and record, or a
    timeout can leave one behind; nothing else would ever remove it, and a library that only grows ends with the watch refusing new
    workouts. Only workouts named with PREFIX are touched: the athlete's own workouts are never deleted. Returns how many were removed."""
    try:
        lib = library()
    except garmin.GaveUp:
        raise
    except Exception as e:
        log.warning("Could not read the Garmin workout library to tidy it (%s)", type(e).__name__)
        return 0
    if lib is None:
        log.warning("The Garmin workout library came back in an unexpected shape; not tidying it")
        return 0
    known = known_ids()
    strays = [w for w in lib if isinstance(w, dict) and str(w.get("workoutName") or "").startswith(PREFIX)
              and w.get("workoutId") is not None and str(w["workoutId"]) not in known]
    n = 0
    for w in strays[:limit]:
        try:
            garmin.call(f"delete stray workout {w['workoutId']}", garmin.client().delete_workout, w["workoutId"])
            n += 1
        except garmin.GaveUp:
            raise
        except Exception as e:
            if _already_gone(e):
                n += 1
            else:
                log.warning("Could not remove the stray workout %s (%s); trying again next time", w["workoutId"], type(e).__name__)
    if n:
        log.info("Garmin library: removed %d workout(s) the plan no longer knows about", n)
    return n


@contextlib.contextmanager
def _push_lock():
    """Only one push to Garmin at a time on this machine, across processes as well as threads: two at once each send a workout for the
    same day and only one is recorded, so the other is left on the watch. Yields False when another push holds the lock."""
    os.makedirs(db.HOME, exist_ok=True)
    f = open(os.path.join(db.HOME, "push.lock"), "a+")     # noqa: SIM115 - held open for the lock's lifetime
    try:
        try:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:                                 # Windows
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        got = True
    except OSError:
        got = False
    try:
        yield got
    finally:
        f.close()                                           # closing the file lets go of the lock


def sync_calendar(c, dry_run=False, progress=lambda m: None):
    if dry_run:
        return _sync_calendar(c, True)
    with _push_lock() as got:
        if not got:
            log.warning("Garmin calendar: another push is running; this one is skipped so no workout is sent twice")
            return (0, 0, 0)
        sweep_strays()
        _check_lap_pace()
        out = _sync_calendar(c, False, progress)
        sweep_strays()
        return out


def _sync_calendar(c, dry_run=False, progress=lambda m: None):
    """Make Garmin match the plan for the next `push_days` days, holding at most MAX_HELD workouts (the nearest days win).
    Workouts for days already gone are taken off first. Returns (sent, removed, unchanged)."""
    today = dt.date.today()
    end = today + dt.timedelta(days=int(c["push_days"]) - 1)
    rows = db.rows("SELECT * FROM plan WHERE date>=? AND date<=? ORDER BY date", (today.isoformat(), end.isoformat()))
    tps = {r["monday"]: r["tp"] for r in db.rows("SELECT monday,tp FROM weeks")}
    counts = [0, 0, 0]
    todo, held = [], 0
    for r in rows:
        d = dt.date.fromisoformat(r["date"])
        tp = tps.get((d - dt.timedelta(days=d.weekday())).isoformat())
        adj = json.loads(r["adjust"]) if r["adjust"] else {}
        day = engine.as_run(dict(r, steps=json.loads(r["steps"]) if r["steps"] else None), adj)
        w = workout(day, tp, c, adj.get("slow", 0.0)) if tp else None
        sw = strength_workout(r["strength"]) if c["strength"] and c["push_strength"] else None
        if held + bool(w) + bool(sw) > MAX_HELD:
            end = d - dt.timedelta(days=1)       # this day and every later one stays off the watch until earlier days pass
            log.info("Garmin calendar: holding %d workouts, the most the watch is sent; %s onward waits", held, r["date"])
            break
        held += bool(w) + bool(sw)
        todo.append((r, w, sw))
    if not dry_run:
        tidy_past()
        rows = _drop_missing([r for r, _, _ in todo], today, end) if todo else []
        todo = [(r2, w, sw) for r2, (_, w, sw) in zip(rows, todo, strict=True)]
    for i, (r, w, sw) in enumerate(todo, 1):
        progress(f"Sending workouts to Garmin: day {i} of {len(todo)}")
        _upsert(r["date"], w, r["garmin_id"], r["pushed_hash"], "garmin_id", "pushed_hash", dry_run, counts)
        _upsert(r["date"], sw, r["strength_id"], r["strength_hash"], "strength_id", "strength_hash", dry_run, counts)
    later = db.rows("SELECT * FROM plan WHERE date>? AND (garmin_id IS NOT NULL OR strength_id IS NOT NULL) ORDER BY date", (end.isoformat(),))
    for r in later:          # sent when the window was wider (push_days lowered, or the plan moved): take it off so only the window is on the watch
        _upsert(r["date"], None, r["garmin_id"], r["pushed_hash"], "garmin_id", "pushed_hash", dry_run, counts)
        _upsert(r["date"], None, r["strength_id"], r["strength_hash"], "strength_id", "strength_hash", dry_run, counts)
    log.info("Garmin calendar%s: %d sent, %d replaced or removed, %d unchanged", " (preview)" if dry_run else "", *counts)
    return tuple(counts)
