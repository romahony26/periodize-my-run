"""The planning rules: next week's training, daily pace adjustment, sick and injured handling.

Fixed rules, no AI. Distances are miles internally; text is rendered in the
athlete's units. A day's session is a list of steps:
  ("d", miles, zone)                 run a distance in a zone (zone None = no target)
  ("r", reps, work_s, zone, rec_s)   repeats by time
  ("strides", n)
  ("h", miles, lo_bpm, hi_bpm)       run a distance holding a heart rate range (pace floats)
  ("rest", seconds)                  stand or walk (every session has a minute of it after the warm-up)
  ("rd", reps, work_m, zone, rec_m)  repeats by distance, jogging the recovery
  ("max", metres)                    all out
"""
import datetime as dt
import json
import re
import statistics

import db
import youth
import jetlag
import profile
import recovery
from assess import MI, ZONES, mean, offrun_steps, projection

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
T_LADDER = [(15, 5, 3, 1), (18, 6, 3, 1), (20, 4, 5, 1), (25, 5, 5, 1), (30, 3, 10, 2), (36, 3, 12, 2), (40, 2, 20, 3)]   # total min, reps, min, rec min
MP_LONG_LADDER = [8, 10, 12, 14]
QUALITY = {"mp", "hmp", "threshold", "10k", "5k"}
ZONE_NAME = {"easy": "easy", "steady": "steady", "mp": "marathon pace", "hmp": "half marathon pace", "threshold": "threshold",
             "10k": "10K pace", "5k": "5K pace"}


def half(x):
    return round(x * 2) / 2


# ---------------------------------------------------------------- rendering
def pace(v, units="mi"):
    s = round((MI if units == "mi" else 1000) / v)
    return f"{s // 60}:{s % 60:02d}"


def hms(s):
    s = round(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def dist(miles, units="mi"):
    if units == "mi":
        return f"{round(miles, 1):g} mi"
    return f"{half(miles * 1.609344):g} km"


def zone_speeds(tp, name, slow=0.0):
    lo, hi = ZONES[name]
    f = 1 - slow if name in QUALITY else 1.0
    return tp * lo * f, tp * hi * f


def zone_pace(tp, name, units="mi", slow=0.0):
    lo, hi = zone_speeds(tp, name, slow)
    u = "/" + units
    return pace(lo, units) + u if lo == hi else f"{pace(hi, units)}–{pace(lo, units)}{u}"


ABBR = {"threshold": "threshold", "10k": "10K pace", "5k": "5K pace", "mp": "MP", "hmp": "HMP", "steady": "steady", "easy": "easy"}


WARMUP_REST_S = 60


def as_run(day, adj):
    """The day as it should be run today: a session turned into an easy run when the warning signs say so (see jobs.adjust)."""
    if not adj or not adj.get("easy") or not day.get("steps") or day.get("type") in ("Rest", "Race"):
        return day
    miles = min(day["miles"], adj["miles"]) if adj.get("miles") else day["miles"]         # a long run eased while recovering is also shortened
    return dict(day, steps=[("d", miles, "easy")], miles=miles, label=f"Easy (was {day['label']})", type="Easy")


def warmup_rest(day):
    """A session's steps with a minute's rest between the warm-up and the hard part."""
    steps = list(day["steps"])
    if len(steps) > 1 and tuple(steps[0][::2]) == ("d", "easy"):
        nxt = steps[1]
        if nxt[0] in ("r", "rd", "h") or (nxt[0] == "d" and nxt[2] in QUALITY):
            steps.insert(1, ("rest", WARMUP_REST_S))
    return steps


def short(day, units="mi"):
    """A few words for the calendar: the heart of the session, without paces."""
    steps = day.get("steps") or []
    if is_club(day):
        return "club or " + short(dict(day, label=""), units) if steps else "club"
    if not steps:
        return ""
    hs = [s for s in steps if s[0] == "h"]
    for s in steps:
        if s[0] == "r":
            m = s[2] / 60
            return f"{s[1]} × {m:g} min {ABBR[s[3]]}"
        if s[0] == "rd":
            return f"{s[1]} × {s[2]} m {ABBR[s[3]]}"
    if len(hs) > 1:
        return f"{len(hs)} stages by heart rate" + (" + 500 m hard" if any(s[0] == "max" for s in steps) else "")
    if hs:
        return f"{dist(hs[0][1], units)} at {hs[0][2]}–{hs[0][3]} bpm"
    for s in steps:
        if s[0] == "d" and s[2] in ("mp", "hmp"):
            return f"{dist(s[1], units)} at {ABBR[s[2]]}"
    ds = [s for s in steps if s[0] == "d"]
    if any(s[2] is None for s in ds):
        return "race"
    st = [s for s in ds if s[2] == "steady"]
    if st:
        return "steady" if len(ds) == 1 else f"last {dist(st[0][1], units)} steady"
    return "easy" + (" + strides" if any(s[0] == "strides" for s in steps) else "")


def describe(day, tp, units="mi", slow=0.0):
    """Readable session text from the steps, with paces for today's fitness (and today's adjustment)."""
    parts = []
    for st in day.get("steps") or []:
        if st[0] == "d":
            z = st[2]
            parts.append(f"{dist(st[1], units)}" + (f" {ZONE_NAME[z]} ({zone_pace(tp, z, units, slow)})" if z else " race"))
        elif st[0] == "r":
            _, n, work, z, rec = st
            w = f"{work // 60:g} min" if work % 60 == 0 else f"{work / 60:g} min"
            parts.append(f"{n} x {w} at {ZONE_NAME[z]} ({zone_pace(tp, z, units, slow)}), {rec // 60:g} min jog" if rec % 60 == 0
                         else f"{n} x {w} at {ZONE_NAME[z]} ({zone_pace(tp, z, units, slow)}), {rec} s jog")
        elif st[0] == "strides":
            parts.append(f"{st[1]} x 20 s strides")
        elif st[0] == "h":
            d = "2400 m" if abs(st[1] - STAGE_MI) < 0.01 else dist(st[1], units)
            parts.append(f"{d} at {st[2]}–{st[3]} bpm")
        elif st[0] == "rest":
            parts.append(f"{st[1]} s rest")
        elif st[0] == "max":
            parts.append(f"{st[1]} m all out")
        elif st[0] == "rd":
            parts.append(f"{st[1]} x {st[2]} m at {ZONE_NAME[st[3]]} ({zone_pace(tp, st[3], units, slow)}) with {st[4]} m easy between, without stopping")
    return "; ".join(parts)


STAGE_MI = 2400 / MI


def hr_levels(hrmax):
    """Working heart rates as offsets from maximum (coaching conventions): marathon about 15-20 below, easy about 50 below, and the test stages between."""
    stages = [int(round((hrmax - o) / 5) * 5) for o in (55, 45, 35, 25, 15)]
    return {"stages": stages, "easy_max": hrmax - 50, "marathon": hrmax - 18, "start_lthr": int(round((hrmax - 38) / 5) * 5), "top_lthr": hrmax - 23}


# ---------------------------------------------------------------- weekly plan
def break_usual(wk):
    """The athlete's usual week: the mean of the three biggest in the window."""
    return mean(sorted(wk, reverse=True)[:3]) or 0.0


def break_return(wk):
    """Coming back from an unplanned break? Returns (target miles, explanation) or None.

    A break is two or more weeks in a row under 40% of the athlete's usual level (the mean of their three biggest weeks in the
    window). The return lasts about as long as the break did, up to four weeks: about half the usual volume first, then three
    quarters, all easy. Rebuilding gradually after time off is standard practice; the halves and quarters are convention. [C]
    """
    if len(wk) < 6:
        return None
    usual = mean(sorted(wk, reverse=True)[:3]) or 0.0
    if usual < 10:
        return None
    low = [m < 0.4 * usual for m in wk]
    back = 0
    while back < len(wk) and not low[-1 - back]:
        back += 1
    brk = 0
    while back + brk < len(wk) and low[-1 - back - brk]:
        brk += 1
    if brk < 2:
        return None
    span = min(brk, 4)
    if back >= span:
        return None
    first = back < max(span // 2, 1)
    return ((0.5 if first else 0.75) * usual,
            f"Return week {back + 1} of {span} after {brk} light weeks: about {'half' if first else 'three quarters'} of your usual volume, all easy. "
            "Fitness fades during a break, so the paces have been eased too.")


ROUTINE_SHORT = 2       # a week with this many fewer runs than the athlete's usual days is a lapse in routine
ROUTINE_RUN_SHARE = 1.5 # in a routine week the longest run is at most this many times the other runs


def title(day, units="mi", sep=" "):
    """A session's name for Garmin: "Threshold 5 x 3 min", "Long run 10.5 mi, last 2.5 mi steady", "Easy 7 mi"."""
    label, steps = day["label"], day.get("steps") or []
    if is_club(day) or day.get("type") == "Race" or not any(s[0] in ("r", "rd", "h") or (s[0] == "d" and s[2] not in ("easy", None)) for s in steps):
        return f"{label} {dist(day['miles'], units)}"
    heart = short(day, units).replace("\u00d7", "x").replace("\u2013", "-")
    if heart.startswith("last "):
        return f"{label} {dist(day['miles'], units)}, {heart}"
    for z, w in (("threshold", " threshold"), ("marathon pace", " at MP"), ("half marathon pace", " at HMP")):
        if label.lower() == z:
            heart = heart.removesuffix(w)            # the label already says it
    return f"{label}{sep}{heart}"


def routine_lapse(st, c):
    """Has running become irregular? Two of the last three weeks with at least two fewer runs than the days the athlete runs, not
    explained by time away, illness or injury. Then the plan rebuilds the habit first: easy runs on every running day, no sessions,
    until two weeks in a row have been run at the usual frequency. Exercise habits form through frequent, consistent repetition
    (Lally and colleagues 2010; Kaushal and Rhodes 2015), and when training stops feeling manageable the advice is to take out
    intensity before anything else (Meeusen and colleagues 2013). Returns the weeks that fell short, or None. [P]"""
    days = int(c.get("run_days") or 0)
    if days < 4:
        return None
    statuses = st.get("statuses") or []

    def off(w):
        start = w["start"] if isinstance(w["start"], dt.date) else dt.date.fromisoformat(str(w["start"]))
        return sum(1 for i in range(7) if _away({"date": start + dt.timedelta(days=i)}, statuses) or _unwell({"date": start + dt.timedelta(days=i)}, statuses))

    short = [w for w in st["weeks"][-3:] if w.get("runs", days) <= days - ROUTINE_SHORT and off(w) < 3]
    return short if len(short) >= 2 else None


PURPOSE = {
    "Club session": "One of the two, never both: the session your club sets, or the one planned here if you do not go. It counts as a hard day, so the days around it are easy.",
    "Long run": "Endurance: the long run builds the fuel stores, the fat burning and the leg resilience that decide the last third of a long race. Easy enough to talk.",
    "Long run with marathon pace": "Race rehearsal: marathon pace on legs that are already tired, with race fuelling. The most specific session for a marathon, so it is rare and well spaced.",
    "Threshold": "Raises the pace you can hold for about an hour, the best single predictor of race times from 10K to the marathon. Comfortably hard: you could say a short sentence.",
    "Intervals": "Raises your aerobic ceiling and makes race pace feel easier. Hard but even: the last repeat should be as fast as the first.",
    "200s": "Speed without strain: quick, relaxed running to improve economy. Never a race; the easy 200s keep it aerobic.",
    "Marathon pace": "Teaches the pace and the effort of the race itself, and how it should feel early on: controlled, almost easy.",
    "Half marathon pace": "Teaches the pace and the effort of the race itself. Firm and steady, not a time trial.",
    "Medium-long run": "The midweek aerobic run of a marathon build: longer than a usual easy day, easy pace with a steady finish. It adds the miles that raise marathon endurance without another hard session.",
    "Steady finish": "A small step up at the end of an easy run: aerobic work a little above easy pace, without the cost of a hard session.",
    "Aerobic run by heart rate": "Builds the aerobic base at a fixed heart rate below threshold. The measure of progress is the pace at that heart rate rising over the weeks.",
    "Aerobic test": "A measurement, not a workout: the same heart rates each time, to see whether the pace at each has improved. Run it rested.",
    "Sharpener": "Keeps the legs used to race pace during a taper without adding fatigue. Short, and it should feel easy.",
    "Easy + strides": "Recovery and volume, plus a few short relaxed sprints to keep the legs quick. The strides are fast but never straining.",
    "Easy": "Recovery and aerobic volume. Easy miles are where most of the adaptation to training happens, and they only work if they are truly easy.",
    "Back-to-back: medium easy": "Tired-legs practice for an ultra: this run makes tomorrow's long run start on used legs, at far less risk than one very long run.",
    "Return: easy": "Getting the routine back after a break. Short and easy on purpose: the aim is to finish wanting more.",
    "Rest": "Adaptation happens between sessions, not during them. A rest day is part of the training.",
}


def purpose(day):
    """One or two sentences on what a planned day is for. `day` needs type and label."""
    label, kind = day.get("label") or "", day.get("type") or ""
    if kind == "Race":
        return "The race. Everything in the plan points here: start at the pace given and no faster."
    if (day.get("adjust") or {}).get("easy"):
        return "Changed to an easy run today because your recovery signs are poor. Absorbing the training already done is worth more than adding to it today."
    return PURPOSE.get(label) or next((v for k, v in PURPOSE.items() if label.startswith(k)), None) or PURPOSE.get({"Long": "Long run", "Key": "Threshold"}.get(kind, "Easy"), "")


WALK_HEAVY_STEPS = 15000      # steps outside runs in a day that count as one recovery sign the next day, about 7 miles [C]
STEP_M = 0.75                 # metres in a walking step, for turning steps into miles
EASY_SHARE_LIMIT = 0.25       # the share of a week's miles that may be faster than easy before the long run gives up its steady finish


def faster_miles(days, tp):
    """Miles of a planned week run faster than easy: steady, race paces, repeats, and the heart-rate aerobic run."""
    out = 0.0
    for d in days:
        for x in d.get("steps") or []:
            if x[0] == "d" and x[2] not in ("easy", None):
                out += x[1]
            elif x[0] == "r":
                out += x[1] * x[2] * tp * ZONES[x[3]][0] / MI
            elif x[0] == "rd":
                out += x[1] * x[2] / MI
            elif x[0] == "h" and "erobic run by heart rate" in (d.get("label") or ""):
                out += x[1]
    return out


PROFILE_REL = {"easy": 0.78, "steady": 0.84, "mp": 0.94, "hmp": 0.985, "threshold": 1.0, "10k": 1.035, "5k": 1.08}


def shape(steps, tp):
    """A session as blocks for drawing: [seconds, effort], effort as a fraction of threshold speed (0 is standing rest). Display only."""
    out = []

    def add(sec, rel):
        if sec > 0:
            out.append([round(sec), rel])
    for x in steps or []:
        if x[0] == "d":
            rel = PROFILE_REL.get(x[2], 1.0)       # a race is drawn at threshold effort
            add(x[1] * MI / (tp * rel), rel)
        elif x[0] == "r":
            for _ in range(int(x[1])):
                add(x[2], PROFILE_REL[x[3]])
                add(x[4], 0.7)
        elif x[0] == "rd":
            for _ in range(int(x[1])):
                add(x[2] / (tp * PROFILE_REL[x[3]]), PROFILE_REL[x[3]])
                add(x[4] / (tp * 0.74), 0.74)
        elif x[0] == "h":
            add(x[1] * MI / (tp * 0.9), 0.9)
        elif x[0] == "strides":
            for i in range(int(x[1])):
                add(20, 1.15)
                if i < x[1] - 1:
                    add(60, 0.7)
        elif x[0] == "max":
            add(x[1] / (tp * 1.12), 1.12)
        elif x[0] == "rest":
            add(x[1], 0)
    return out


def age_on(birth, day):
    try:
        b = dt.date.fromisoformat(str(birth)[:10])
    except ValueError:
        return None
    return day.year - b.year - ((day.month, day.day) < (b.month, b.day))


def goal_race(races, monday):
    a = [r for r in races if r["priority"] == "A" and r["date"] >= monday]
    return min(a, key=lambda r: r["date"]) if a else None


def away_days(monday, statuses):
    """How many days of the week starting `monday` are spent away on a trip or a holiday that does not keep the long run."""
    return sum(1 for i in range(7) if _away({"date": monday + dt.timedelta(days=i)}, statuses or []))


def plan(st, c, L, races):
    """The week's plan. A marathon-pace long run is held back for a week when it would lift the week more than 20% above the best of the
    last three: its minimum size, not the week's target, is what lifts the total, and a week raised by 20% or more was followed by more
    injuries in one study (Damsted and colleagues, 2019). Found by running the planner on 600 real athletes' histories."""
    c, y = youth.apply(c, st["monday"]), youth.limits(c, st["monday"])
    too_long = [r for r in races if y and r["miles"] > y["race"] and r["date"] >= st["monday"]]
    races = [r for r in races if r not in too_long]
    pl = _plan(st, c, L, races)
    if y:
        pl["why"].insert(0, youth.reason(y, c["units"]))
        pl["why"] += [f"{r['name']} is not planned for: it is longer than this app plans for at {y['age']}." for r in too_long]
    goals = [r for r in races if r["priority"] == "A" and r["date"] >= st["monday"]]
    if len(goals) > 1 and pl["mode"] == "build":
        pl["why"].append(f"You have {len(goals)} goal races. Training can peak for only one at a time, and the nearest ({goals[0]['name']}) sets this plan: "
                         "set the others to tune-up races if they should not.")
    recent_best = max([w["mi"] for w in st["weeks"][-3:]] or [0])
    if pl["mode"] == "build" and pl["done"]["mp_long"] and recent_best >= 8 and pl["total"] > 1.20 * recent_best:
        alt = _plan(dict(st, no_mp_long=True), c, L, races)
        if alt["total"] < pl["total"]:
            alt["why"].append("Marathon-pace long run held back this week: with it the week would be more than 20% above your best of the last three, "
                              "and a 20% rise was followed by a higher injury risk over three weeks in one study of half-marathon trainees (Damsted and colleagues, 2019). It comes a week later. [P]")
            pl = alt
    if pl.get("away"):      # the trip trims the runs after the week is planned: the next week must start from what the week will really hold
        shaped = apply_status([dict(d) for d in pl["days"]], st.get("statuses") or [], (c.get("blocked_days") or []) + (c.get("maybe_days") or []))
        pl["projected_total"] = sum(d["miles"] or 0 for d in shaped)
        pl["projected_long"] = max((d["miles"] or 0 for d in shaped), default=0)
    return pl


CLUB = "Club session"
CLUB_MILES = 4.0              # what a club session is taken to cover until there are two on that weekday to learn from [C]


def is_club(day):
    return str(day.get("label") or "").startswith(CLUB)      # "Club session or threshold": the second half is for a day without the club


def club_miles(weekday, today=None):
    """How far a club session on this weekday usually is: the middle of what was run on it in the last six weeks. Nothing to type in."""
    today = today or dt.date.today()
    days = {}
    for r in db.rows("SELECT date, dist_m FROM activities WHERE sport='running' AND date>=? AND date<?", ((today - dt.timedelta(days=42)).isoformat(), today.isoformat())):
        if dt.date.fromisoformat(r["date"]).weekday() == weekday:
            days[r["date"]] = days.get(r["date"], 0) + (r["dist_m"] or 0) / MI
    ran = [m for m in days.values() if m >= 1]
    return half(min(max(statistics.median(ran), 2), 8)) if len(ran) >= 2 else CLUB_MILES


def club_note(mode, nth, young):
    if mode in ("recover", "postrace", "return", "routine"):
        return "An easier week: tell the coach, and run the club session easy. Not going? Do the easy run planned here instead."
    if mode in ("taper", "race", "down"):
        return "A lighter week: at club do about half of the hard part, and jog the rest. Not going? Do the run planned here instead."
    if young and nth > 0:
        return "One hard session a week is enough at your age, and you already have it: ask the coach for the easier version of this one. Not going? Do the easy run planned here instead."
    return "Going to club? Do the session your coach sets and leave this one. Not going? Do the session planned here. One or the other, never both."


def _plan(st, c, L, races):
    mon, tp = st["monday"], st["tp"]
    goal = goal_race(races, mon)
    gm = goal["miles"] if goal else None
    gtype = "general" if gm is None else "ultra" if gm > 30 else "marathon" if gm >= 20 else "half" if gm >= 10 else "short"
    wtr = (goal["date"] - mon).days // 7 + 1 if goal else None
    week_end = mon + dt.timedelta(days=7)
    this_races = sorted([r for r in races if mon <= r["date"] < week_end], key=lambda r: r["date"])
    # a week at half volume to recover is for a half marathon or longer; after a 5K or 10-mile race the easy days around it are enough [C]
    last_races = [r for r in races if mon - dt.timedelta(days=7) <= r["date"] < mon and r["miles"] >= 13]
    raced_last = any(mon - dt.timedelta(days=7) <= r["date"] < mon for r in races)      # a race week is light by plan, not a lapse: no return week after it
    # a train-through race ("C") changes nothing about the kind of week: it is run inside normal training, with only the day before kept short [C]
    through = [r for r in this_races if r["priority"] == "C"]
    this_races_bc = [r for r in this_races if r["priority"] != "C"]
    short_tuneup = bool(this_races_bc) and all(r["miles"] < 10 and r["priority"] != "A" for r in this_races_bc)
    specific = wtr is not None and wtr <= L["specific_weeks"]
    wk = [w["mi"] for w in st["weeks"]]
    last4 = wk[-4:]
    ref = mean(last4) or 0.0
    why = []

    # ---- kind of week ----
    full, peak6 = 0, max(wk[-6:] or [0])
    for m in reversed(wk):
        if peak6 and m >= 0.85 * peak6:
            full += 1
        else:
            break
    prior3 = mean(wk[-4:-1]) or 0.0
    comeback = break_return(wk)
    age, young = age_on(c.get("birth_date"), mon) if c.get("birth_date") else None, youth.limits(c, mon)
    build_weeks = c["build_weeks_before_down"]
    if age and age >= 50 and not db.rows("SELECT 1 FROM settings WHERE key='build_weeks_before_down'"):
        build_weeks = min(build_weeks, 2)      # from 50, a down week every third week: recovery takes longer with age [C]
    taper_weeks = (2, 3) if gtype in ("marathon", "ultra") else (2,)      # 5K to half: the week before race week (8-14 days in all)
    # the markers are noisy and move together, so two signs in one week do not make a recovery week: they must persist from the week
    # before (or three appear together). Without last week's record (unknown), the old rule applies [P]
    away_n = away_days(mon, st.get("statuses"))
    prev_flags = st.get("flags_prev")
    persisted = prev_flags is None or len(prev_flags) >= 1 or len(st["flags"]) > c["flags_to_back_off"]
    if len(st["flags"]) >= c["flags_to_back_off"] and not persisted:
        why.append("Warning signs this week (" + "; ".join(st["flags"]) + "): the volume is held level. If they are still there next week it becomes a recovery week.")
    if this_races and this_races[-1]["priority"] == "A":
        mode = "race"
    elif wtr in taper_weeks:
        mode = "taper"
    elif this_races_bc:
        mode = "tuneup"
    elif away_n >= 4:
        mode = "down"
        why.append(f"Away {away_n} days (a trip or holiday): this is the down week. The runs on those days are short and optional, and the week after "
                   "goes back to building where you left off, with no return week. A few days of lighter running cost very little fitness. [P]")
    elif last_races or st["longest_10d"] >= 26:
        mode = "postrace"
        why.append("Recovery week: you raced or ran very long in the last 10 days.")
    elif len(st["flags"]) >= c["flags_to_back_off"] and persisted:
        mode = "recover"
        why.append("Recovery week: " + "; ".join(st["flags"]) + ".")
    elif comeback:
        mode = "return"
        why.append(comeback[1])
    elif c.get("routine_weeks", True) and routine_lapse(st, c):
        lapse = routine_lapse(st, c)
        mode = "routine"
        why.append(f"Routine week: {len(lapse)} of the last three weeks had {' and '.join(str(w['runs']) for w in lapse)} runs against your usual "
                   f"{c['run_days']} days. The habit comes first: an easy run on every running day and no sessions, until two weeks in a row are "
                   "run at your usual frequency. Getting out the door matters more than any single run. [P]")
    elif prior3 > 8 and wk[-1] < 0.5 * prior3 and not st.get("last_away") and not raced_last:
        mode = "return"
        why.append(f"Return week: last week was well below your recent level ({dist(half(wk[-1]), c['units'])} against {dist(half(prior3), c['units'])}). "
                   "Missed sessions are not made up.")
    elif full >= build_weeks and 0.75 * mean(wk[-full:]) >= c["min_miles"]:      # below that a down week is no smaller than the week it follows, and one came every week for good
        mode = "down"
        why.append(f"Down week: {full} full weeks in a row" + (" (every third week from age 50)." if build_weeks < c["build_weeks_before_down"] else "."))
    else:
        mode = "build"

    # ---- weekly miles ----
    cap = L["peak_miles"] if specific else L["base_cap_miles"]
    quality_new = st["prev_t_min"] < 8
    if mode == "build":
        base = max(ref, 0.92 * max(last4 or [0]))
        proven = L.get("proven_miles") or cap           # the most held for 8 weeks in the last year without breaking down after
        gap = (L.get("weeks_unbroken") if L.get("weeks_unbroken") is not None else 99) < 3
        # a down week pulls the average down, so each build would start a little lower than the last and the volume never climbed:
        # a build week starts from the best 3-week average of the last 6 weeks, and from last week if that was a build week [P]
        level = max((mean(wk[i:i + 3]) for i in range(max(len(wk) - 6, 0), len(wk) - 2)), default=0.0)
        past = L.get("past_miles") or 0.0
        if not (quality_new or gap) and level > base and wk[-1] >= 0.85 * level:
            base = max(base, level, wk[-1])
        elif not (quality_new or gap) and level > base:
            base = max(base, level)
        # a week run at nine tenths or more of the best of the last four is the level to build from. Without this a light week
        # (a tune-up race, a missed week) stalled the build for three weeks, each one starting again from 92% of the earlier best [P]
        if not (quality_new or gap) and last4 and wk[-1] >= 0.90 * max(last4):
            base = max(base, wk[-1])
        rec = st.get("recovery") or {"level": "ok", "steady": [], "flags": []}
        hold = rec["level"] == "hold" and not (quality_new or gap)
        grow = 1.0 if quality_new or gap or hold else 1 + c["weekly_increase"]
        new_ground = not (quality_new or gap or hold) and base * grow > proven
        # past the level held in the last year the step is half the weekly rate, or the full rate once the last three weeks were run at 95% or
        # more of the planned miles. Recovery signs can hold the build level but never speed it: HRV-guided trials used them to pull intensity
        # back, not to add volume, and watch readings are too noisy to give a green light [P]
        earned = bool(st.get("completed3")) or st.get("streak", 0) >= 3
        # the full weekly step, past what has been held before too: the goal sets the direction, and history is said, not enforced
        # (until 2.10.4 the step was halved here until three weeks had been run at 95%). Recovery holds and the 20% limit below stay.
        step = c["weekly_increase"]
        if new_ground:      # up to the proven level at the usual rate, beyond it at the step: consistency before more miles
            grow = max(1 + step, min(grow, proven / base if base else grow))
        target = min(base * grow, cap)
        toward = f", toward {dist(half(past), c['units'])}, which you have held before" if past > proven else ""
        why.append("Volume held level because fast running is being reintroduced; one change at a time." if quality_new
                   else "Volume held level: there was a week or more without running in the last three weeks. The routine comes back before the miles do." if gap
                   else "Volume held level: your recovery is showing strain (" + "; ".join(rec["flags"]) + "). The build carries on when it clears." if hold
                   else f"Volume is at your cap for this phase ({dist(cap, c['units'])})." if target >= cap
                   else f"Volume up {grow - 1:.0%}{toward}: more than you have held for eight weeks in the last year ({dist(half(proven), c['units'])}), "
                        + ("This is new ground and you have run the last three weeks as planned, so it is the right time for it." if earned else
                           "This is new ground, and the last three weeks were not all run as planned: the miles only count if you run them, so make these weeks whole.")
                        + " A recovery warning holds it level." if new_ground
                   else f"Volume up {c['weekly_increase']:.0%} on your recent level.")
        recent_best = max(wk[-3:] or [0])
        if recent_best >= 8 and target > 1.20 * recent_best:
            # a rise of 20 to 60% carried more risk over three weeks in one study (Damsted and colleagues, 2019); a convention, not a tested limit. This stops a dip in the last
            # weeks being "made up" in one step by planning back to the eight-week average
            target = 1.20 * recent_best
            why.append(f"Volume rise limited to 20% above your best of the last three weeks ({dist(half(recent_best), c['units'])}). "
                       "A rise of 20 to 60% carried more injury risk over three weeks in one study of half-marathon trainees (Damsted and colleagues, 2019); the 20% limit is a convention, not a tested threshold. [P]")
        boost = c.get("volume_boost") or 0.0
        if boost and not quality_new and not gap:
            # the athlete's own choice, applied after the limit above, so it is the one rule in this block they can override; build weeks only
            target *= 1 + boost
            why.append(f"Volume raised a further {boost:.0%} because you set extra volume. This goes past the 20% limit above, which is the research-backed figure; "
                       "set it back to 0% if injuries or illness start to show.")
    else:
        target = {"down": 0.75 * (mean(wk[-full:]) if full else ref), "recover": 0.70 * ref, "return": comeback[0] if comeback else 0.80 * prior3,
                  # one change at a time: running more often is the change, so the volume holds at the best recent week (at least 3 miles a run) [P]
                  "routine": max(min(break_usual(wk), max(wk[-3:] or [0])), min(break_usual(wk), 3 * int(c["run_days"]))),
                  "postrace": min(0.5 * ref, 25), "tuneup": (0.90 if short_tuneup else 0.75) * ref,
                  "taper": ((0.80 if wtr == 3 else 0.65 if gtype in ("marathon", "ultra", "half") else 0.70) - (L.get("taper_shift") or 0.0)) * max(ref, 0.9 * max(wk[-6:] or [0])),
                  "race": 0.4 * ref}[mode]
        if mode == "taper" and L.get("taper_shift"):
            why.append(f"Taper cut {'deeper' if L['taper_shift'] > 0 else 'lighter'} than the usual by {abs(L['taper_shift']):.0%} of your normal week: across your past races you raced better that way.")
    target = max(target, c["min_miles"])
    if young:
        target = min(target, young["miles"])

    # ---- layout ----
    # Offsets are days after the long run (0 = long run day). Days the athlete cannot run are never used.
    Ld = c["long_day"]
    maybe = [j for j in c.get("maybe_days") or [] if j not in (c.get("blocked_days") or [])]
    blocked = {(d - Ld) % 7 for d in (c.get("blocked_days") or []) + maybe} - {0}      # a maybe day never carries a run the week relies on
    n = max(2, min(int(c["run_days"]), 6, 7 - len(blocked)))
    club = sorted((d - Ld) % 7 for d in set(c.get("club_days") or []) if (d - Ld) % 7 and (d - Ld) % 7 not in blocked)
    hard = [0] + club        # a club session is a hard day someone else has fixed: the plan is built around it

    def pick(prefs):
        for o in prefs:
            if o not in blocked and o not in hard and all(abs(o - h) != 1 and abs(o - h) != 6 for h in hard):
                hard.append(o)
                return o
        return None

    two_ok = n >= 5 and target >= 20 and not young       # under 20 miles a week two sessions and a long run alone are more than the week holds (found on real athletes' histories)
    club.sort(key=lambda o: (o in (1, 6), o))      # the plan's own sessions go on the club days first, one clear of the long run before one beside it
    k1o = club[0] if club else pick([3, 2, 4])
    k2o = None
    if two_ok and k1o is not None:
        k2o = club[1] if len(club) > 1 else pick([3, 2, 4, 5] if club else [5, 4, 2])
    two_keys = k2o is not None
    key1 = (Ld + k1o) % 7 if k1o is not None else None
    key2 = (Ld + k2o) % 7 if k2o is not None else None
    free = [o for o in (2, 4, 6, 5, 3, 1) if o not in blocked and o not in hard]
    easy_slots = [(Ld + o) % 7 for o in free[:max(n - len(hard), 0)]]
    hard_ok = mode in ("build", "down", "taper", "tuneup")
    done = {"t_min": 0, "mp_mid": 0, "mp_long": 0, "lthr_mi": 0}
    t_prev = st["prev_t_min"]
    week_no = mon.isocalendar()[1]

    # threshold session
    t_cap = 40 if gtype in ("marathon", "half") else 30   # shorter for 5K/10K and ultra goals
    if young:
        t_cap = youth.THRESHOLD_MIN
    step = next((s for s in T_LADDER if s[0] > t_prev + 1), T_LADDER[-1])
    if mode in ("down", "taper") or t_prev > 45:
        step = T_LADDER[min(max(T_LADDER.index(step) - 2, 0), 4)]
    while step[0] > t_cap:
        step = T_LADDER[T_LADDER.index(step) - 1]
    t_min, t_n, t_rep, t_rec = step

    def threshold_day():
        done["t_min"] = t_min
        why.append(f"Threshold: {t_min} minutes in total (your biggest session in the last 3 weeks had {t_prev:.0f} minutes at threshold or faster).")
        return "Threshold", [("d", 2, "easy"), ("r", t_n, t_rep * 60, "threshold", t_rec * 60), ("d", 2, "easy")], half(4 + t_min * 60 * tp / MI)

    def interval_day(zone, reps, work, rec):
        if young:
            reps = min(reps, 6 if work <= 120 else 4)       # 12 to 14 minutes of fast running
        return "Intervals", [("d", 2, "easy"), ("r", reps, work, zone, rec), ("d", 2, "easy")], half(4 + reps * (work * tp * ZONES[zone][0] + rec * tp * 0.7) / MI)

    # marathon-pace long run
    mp_long = 0
    since_long = (mon - st["last_mp_long"]).days if st["last_mp_long"] else 99
    if gtype == "marathon" and mode == "build" and specific and wtr >= 4 and since_long >= 13 and st["prev_mp_mid"] >= min(5, max(half(0.20 * target), 3)) and not st.get("no_mp_long"):
        mp_long = next((m for m in MP_LONG_LADDER if m > st["prev_mp_long"] + 0.5), MP_LONG_LADDER[-1])
        if wtr <= 5:
            mp_long = min(mp_long, 6)
        # the block at pace may be a quarter of the week at most, so a low-mileage week gets a shorter one, or none under 4 miles:
        # run on 600 real runners' histories, a fixed 8 miles at pace was more than 35% of a 22-mile week [P]
        mp_long = min(mp_long, half(EASY_SHARE_LIMIT * target))
        if mp_long < 4:
            mp_long = 0

    # long run
    lr_cap = L["long_run_cap_specific"] if specific else L["long_run_cap_base"]
    if gtype != "ultra":
        three_h = 3 * 3600 * tp * ZONES["easy"][0] / MI       # miles in about three hours at the slow end of easy pace
        if three_h < lr_cap:
            lr_cap = max(three_h, L["long_run_floor"])
            why.append(f"Long run kept to about three hours ({dist(half(lr_cap), c['units'])}): beyond that the injury and recovery cost outweighs the gain. [C]")
    safe = max(st["longest_30d"] * 1.10, L["long_run_floor"])
    if mode in ("build", "down", "taper", "tuneup"):
        # a third of the week before the race-specific phase, so the easy days keep their runs; up to 38% inside it, where the long run is the point [C]
        lr = min(lr_cap, safe, max((0.38 if mode == "build" and specific else 0.33) * target, L["long_run_floor"]))
        if mp_long:
            lr = min(max(mp_long + 5, 0.75 * lr_cap), safe, lr_cap)
            mp_long = max(min(mp_long, lr - 4), 0)
        if st["longest_30d"] * 1.10 < lr_cap and lr >= safe - 0.25 and mode == "build":
            why.append(f"Long run limited to 10% beyond your longest run of the last 30 days ({dist(half(st['longest_30d']), c['units'])}).")
    elif mode == "routine":
        # the runs are even: no day is big enough to put off, and the long run is only a little longer than the rest [P]
        lr = min(ROUTINE_RUN_SHARE * target / max(n, 1), safe, lr_cap)
    else:
        lr = min(0.30 * target, {"recover": 12, "postrace": 8}.get(mode, safe), lr_cap)
    lr = half(lr)
    if mp_long:
        long_day = ("Long run with marathon pace", [("d", 3, "easy"), ("d", mp_long, "mp"), ("d", lr - mp_long - 3, "easy")], lr)
        done["mp_long"] = mp_long
        why.append(f"Marathon-pace long run this week ({dist(mp_long, c['units'])} at pace). It is the week's fast running: the midweek run is easy all the way and the second session is dropped, "
                   "so about four fifths of the week stays easy.")
    elif hard_ok and not quality_new and gtype != "ultra":
        fin = half(lr * 0.25)       # the steady part is the last quarter, and only in a week with room for it (see the easy share below) [C]
        long_day = ("Long run", [("d", lr - fin, "easy"), ("d", fin, "steady")], lr)
    else:
        long_day = ("Long run", [("d", lr, "easy")], lr)

    # first key session: race-specific work
    medium_long = gtype in ("marathon", "half", "ultra") and mode == "build"
    k1 = half(min(max((0.25 if medium_long else 0.21) * target, 8 if medium_long else 5), 14))       # a midweek medium-long run for the longer goals [C]
    mp_ready = t_prev >= 15 or st["prev_mp_mid"] >= 3
    # before the race-specific phase, the midweek session is a heart-rate aerobic run rather than race-pace work
    aero_ok = bool(c.get("aero_runs", True)) and two_keys and mode == "build" and not specific and not quality_new and week_no % 2 == 0     # every other week: it leans on wrist heart rate
    one_key_threshold = not two_keys and week_no % 2 == 1
    if mode == "tuneup" and short_tuneup and gtype in ("marathon", "half", "ultra"):
        # the race takes the long run's place, so the midweek run carries the week's endurance: a week without a longer run is the cost to avoid [P]
        k1 = half(min(max(0.30 * target, 8), 13, safe))
        why.append(f"Tune-up race week: the race is short, so the week keeps most of its miles and a longer midweek run ({dist(k1, c['units'])}) stands in for the long run. "
                   "Steady weeks count for more toward the goal race than being fresh for a tune-up.")
    if young and not hard_ok:
        k1 = half(min(max(0.3 * target, youth.MIN_RUN), young["long"]))
    if not hard_ok:
        key1_day = ("Easy", [("d", k1, "easy")], k1)
    elif mode == "tuneup":
        key1_day = ("Sharpener", [("d", half(k1 / 2), "easy"), ("r", 3, 180, "threshold", 60), ("d", max(half(k1 / 2) - 1.5, 1), "easy")], k1)
    elif mp_long:
        # the marathon-pace long run is the week's fast running: a second block at pace or a threshold session midweek put about
        # 40% of the week above easy [C]
        key1_day = ("Medium-long run", [("d", k1, "easy")], k1)
    elif one_key_threshold and not quality_new or (not two_keys and quality_new):
        key1_day = threshold_day()
    elif gtype == "marathon" and mode in ("build", "taper") and mp_ready and not aero_ok:
        m = min(max(round(st["prev_mp_mid"]) + 1, 4), 8 if specific else 6)
        m = min(m, max(half(0.20 * target), 3))       # a fifth of the week at most, so a low-mileage week keeps its easy share [P]
        if mode == "taper":
            m = max(m - (2 if wtr == 3 else 4), 3)
        k1 = max(k1, m + 4)
        a = half((k1 - m) / 2)
        key1_day = ("Marathon pace", [("d", a, "easy"), ("d", m, "mp"), ("d", k1 - m - a, "easy")], k1)
        done["mp_mid"] = m
        why.append(f"Marathon pace midweek: {dist(m, c['units'])} (your longest midweek block in the last 3 weeks was {dist(half(st['prev_mp_mid']), c['units'])}).")
    elif gtype == "half" and specific and mode in ("build", "taper") and mp_ready:
        m = min(max(3 + (L["specific_weeks"] - wtr) // 2, 3), 6) - (2 if mode == "taper" else 0)
        k1 = max(k1, m + 4)
        a = half((k1 - m) / 2)
        key1_day = ("Half marathon pace", [("d", a, "easy"), ("d", m, "hmp"), ("d", k1 - m - a, "easy")], k1)
    elif gtype in ("short", "general") and mode in ("build", "taper") and t_prev >= 15:
        key1_day = interval_day("5k", 8 if specific else 6, 120, 120) if week_no % 2 == 0 else interval_day("10k", 6 if specific else 5, 210, 120)
        why.append("Faster intervals: race-pace work for a shorter goal race.")
    else:
        fin = min(max(round(0.25 * k1), 2), 4) if mode == "build" else 2
        key1_day = ("Medium-long run" if medium_long else "Steady finish", [("d", k1 - fin, "easy"), ("d", fin, "steady")], k1)

    # heart-rate aerobic run: hold a heart rate below threshold, let the pace come to you
    hl = hr_levels(L["hrmax"])
    lthr = c.get("aero_lthr") or hl["start_lthr"]
    if aero_ok and not mp_long and key1_day[0] in ("Steady finish", "Medium-long run"):
        m_ = min(max(round(st.get("prev_lthr_mi", 0)) + 1, 5), 10)
        key1_day = ("Aerobic run by heart rate", [("d", 1.5, "easy"), ("h", m_, lthr, lthr + 5), ("d", 1, "easy")], m_ + 2.5)
        done["lthr_mi"] = m_
        why.append(f"Aerobic run by heart rate: {dist(m_, c['units'])} at {lthr}–{lthr + 5} bpm. Hold the heart rate and let the pace float; slow down rather than let it rise. "
                   "The heart rate moves up 5 only when you can run 10 miles there without the pace fading.")

    if club:
        names = " and ".join(DAY_NAMES[(Ld + o) % 7] for o in club)
        why.append(f"Club on {names}: the plan's own hard running goes on the same day, as the session to do if you do not go to club. One or the other, never both"
                   + ("." if len(club) > 1 or not two_keys else ", and the plan sets one more session on another day."))
        if young and len(club) > 1:
            why.append(f"{len(club)} club sessions a week is more hard running than this app would plan at {young['age']}: make one of them easy.")
        if any(o in (1, 6) for o in club):
            why.append("A club session is next to your long run, so the long run is easy all the way.")

    # second key session
    key2_day = None
    if two_keys and hard_ok and not mp_long and mode != "tuneup":
        if gtype == "marathon" and week_no % 3 == 0 and t_prev >= 18 and mode == "build":
            if specific:
                key2_day = interval_day("10k", 6, 210, 120)
                why.append("Faster intervals this week: every third week, once threshold work is established.")
            else:
                key2_day = interval_day("5k", 6 if t_prev >= 25 else 5, 180, 120)
                why.append("Faster intervals this week, at 5K pace: before the race-specific phase the fast work aims at your maximal aerobic capacity, "
                           "and well-trained runners need running this fast to raise it (Midgley and colleagues, 2006). Marathon-pace work takes over later.")
        elif week_no % 3 == 1 and mode == "build" and not specific and t_prev >= 18:
            n200 = min(15 + 5 * int(st.get("prev_200s", 0) >= 15) + 5 * int(st.get("prev_200s", 0) >= 20), 25)
            key2_day = ("200s", [("d", 2, "easy"), ("rd", n200, 200, "5k", 200), ("d", 1.5, "easy")], half(3.5 + n200 * 400 / MI))
            why.append("200s: quick but relaxed running with equal easy running between, to practise moving fast without hard effort. Keep the gap between fast and easy; do not race it.")
        else:
            key2_day = threshold_day()
    # an athlete whose fitness has followed miles more than hard running: before the race-specific phase, every other week swaps the
    # second session for an easy run. The week's distance is unchanged.
    if L.get("emphasis") == "miles" and key2_day and mode == "build" and not specific and week_no % 2 == 0:
        key2_day = None
        why.append("One hard session this week, not two: over your history your fitness has risen with miles more than with hard running, "
                   "so before the race-specific phase every other week puts that day into easy running. The week's distance is unchanged.")
    # the monthly Aerobic test replaces the second session (or the first, with one session a week): rested, flat, windless if possible
    test_due = c.get("aero_test", True) and mode in ("build", "down") and not through and (mon.toordinal() // 7) % max(int(c.get("aero_test_weeks", 4)), 2) == 0
    if test_due and target >= 15 and (not club or two_keys and k2o not in club):      # never on a club day: a test needs the day to itself
        short = c.get("aero_format", "short") != "original"
        if short:
            # the athlete's shorter version: one-mile stages run continuously, then 500 m all out (which also checks maximum heart rate)
            stg = hl["stages"][:4] if L["peak_miles"] >= 25 else hl["stages"][:3]
            steps_ = [("d", 1, "easy")] + [("h", 1, bpm - 2, bpm + 2) for bpm in stg] + [("max", 500), ("d", 0.5, "easy")]
            test_day = ("Aerobic test", steps_, half(1.5 + len(stg) + 500 / MI + 0.2))
            how = f"one mile at each of {', '.join(str(x) for x in stg)} bpm without stopping, then 500 m all out"
        else:
            stg = hl["stages"] if L["peak_miles"] >= 40 else hl["stages"][1:] if L["peak_miles"] >= 25 else hl["stages"][1:4]
            steps_ = [("d", 1.5 if len(stg) > 3 else 1, "easy")]
            for i, bpm in enumerate(stg):
                steps_ += [("h", STAGE_MI, bpm - 2, bpm + 2)] + ([("rest", 90)] if i < len(stg) - 1 else [])
            steps_.append(("d", 1 if len(stg) > 3 else 0.5, "easy"))
            test_day = ("Aerobic test", steps_, half((2.5 if len(stg) > 3 else 1.5) + len(stg) * STAGE_MI + 0.24))
            how = f"{len(stg)} stages of 2400 m at rising heart rates, 90 s rest between"
        if two_keys:
            key2_day = test_day
        else:
            key1_day = test_day
        done["t_min"] = 0
        why.append(f"Aerobic test this week: {how}. Ease up to each heart rate and hold it; never start fast and slow down. "
                   "Compare the paces with last time: the same heart rate, faster, is the proof the training is working.")

    if young and hard_ok:
        was, key1_day = key1_day, youth.fit_session(key1_day, target, young)
        if key1_day[0] == "Easy + strides" != was[0]:
            done["t_min"] = done["mp_mid"] = 0
            why[:] = [w for w in why if not w.startswith(("Threshold:", "Faster intervals"))]
            why.append("No hard session this week: it would be too much of a week this short. A few strides after an easy run keep some quickness in the legs.")

    # ---- assemble ----
    week = {i: {"type": "Rest", "label": "Rest", "miles": 0, "steps": None} for i in range(7)}
    week[Ld] = {"type": "Long", "label": long_day[0], "steps": long_day[1], "miles": long_day[2]}
    if key1 is not None and mode != "routine" and not club:
        week[key1] = {"type": "Key" if key1_day[0] != "Easy" else "Easy", "label": key1_day[0], "steps": key1_day[1], "miles": key1_day[2]}
    for nth, o in enumerate(club):
        d_ = (Ld + o) % 7
        alone = (key1_day if nth == 0 else key2_day if nth == 1 and two_keys else None) if hard_ok else None
        if not alone:      # no hard session left to set, or not a week for one: an easy run about as long as club usually is
            m = min(club_miles(d_), young["long"] if young else 8)
            alone = ("Easy + strides", [("d", m, "easy"), ("strides", 6)], m) if hard_ok else ("Easy run", [("d", m, "easy")], m)
        week[d_] = {"type": "Key", "label": f"{CLUB} or {alone[0][0].lower() + alone[0][1:]}", "steps": list(alone[1]), "miles": alone[2], "note": club_note(mode, nth, young)}
    if any(o in (1, 6) for o in club) and long_day[0] == "Long run":
        week[Ld]["steps"] = [("d", long_day[2], "easy")]
    slots = list(easy_slots) + ([key1] if key1 is not None and mode == "routine" and not club else [])
    if two_keys and k2o not in club:
        if key2_day:
            week[key2] = {"type": "Key", "label": key2_day[0], "steps": key2_day[1], "miles": key2_day[2]}
        else:
            slots.append(key2)
    # ultra goals: a medium run the day before the long run in the specific phase (tired-legs practice)
    b2b = (Ld + 6) % 7
    if gtype == "ultra" and specific and mode == "build" and b2b in slots and lr >= 14:
        m = half(min(0.4 * lr, 12))
        week[b2b] = {"type": "Easy", "label": "Back-to-back: medium easy", "steps": [("d", m, "easy")], "miles": m}
        slots.remove(b2b)
        why.append("Back-to-back weekend: a medium easy run the day before the long run, to practise running on tired legs.")
    for r in through:
        # the day before a train-through race is a short easy run; the other easy days carry the miles it gives up. The race is the week's
        # hard effort in place of a session two days before it, which becomes easy running of the same length: three hard days in a week
        # put too much of it above easy [P]
        i, race_days = r["date"].weekday(), {x["date"].weekday() for x in this_races}
        if i - 1 >= 0 and i - 1 not in race_days and (i - 1 in slots or week[i - 1]["type"] == "Key"):
            week[i - 1] = {"type": "Easy", "label": "Easy + strides", "steps": [("d", 3, "easy"), ("strides", 4)], "miles": 3}
            if i - 1 in slots:
                slots.remove(i - 1)
        if i - 2 >= 0 and i - 2 not in race_days and week[i - 2]["type"] == "Key":
            m = week[i - 2]["miles"]
            week[i - 2] = {"type": "Easy", "label": "Easy", "steps": [("d", m, "easy")], "miles": m}
    if through:
        why.append(f"Training through {through[0]['name']}: the week is planned as a normal week, with no taper and no rest day after it. "
                   "The day before is a short easy run, and the race takes the place of a hard session two days before it.")
    planned = sum(d["miles"] for d in week.values())
    race_on_long = next((r for r in this_races if r["date"].weekday() == Ld), None)
    if race_on_long and short_tuneup:       # the race replaces the long run below: count the race day, not the long run, so the easy days make up the difference
        planned += race_on_long["miles"] + 3 - week[Ld]["miles"]
    elif race_on_long and race_on_long["priority"] == "C":
        # a train-through race in the long run's place: the easy days take back half of the long run's miles, not all of them, so no easy
        # day turns into a second long run in a week that already has a race and a session [C]
        planned += (race_on_long["miles"] + 2 - week[Ld]["miles"]) / 2
    rem = max(target - planned, 0)
    fixed = c.get("easy_run_miles")
    if fixed and mode not in ("race", "taper", "recover", "postrace"):
        # the athlete's own easy-day length: every easy day is that long and the week's total follows from it. Their choice, not the
        # research's: the week can come out above or below the miles worked out for it, and the reasons say by how much
        each = half(fixed) if slots else 0
        total_fixed = planned + each * len(slots)
        if slots and abs(total_fixed - target) >= 1:
            why.append(f"Easy days are {dist(each, c['units'])} each (your setting), so the week is {dist(half(total_fixed), c['units'])} "
                       f"against the {dist(half(target), c['units'])} worked out for it.")
    else:
        while len(slots) > 1 and rem / len(slots) < c["min_easy_run_miles"]:
            slots.pop()
        each = min(half(rem / len(slots)), c["max_easy_run_miles"], max(week[Ld]["miles"], youth.MIN_RUN) if young else 99) if slots else 0
    strides_day = slots[0] if slots else None
    for s in slots:
        if each <= 0:
            continue
        st_ = [("d", each, "easy")] + ([("strides", 6)] if s == strides_day and mode not in ("recover", "postrace", "return", "routine") else [])
        week[s] = {"type": "Easy", "label": "Easy + strides" if len(st_) > 1 else "Easy", "steps": st_, "miles": each}

    # most of the week is easy: when the sessions already put more than a quarter of the miles above easy, the long run is all easy [P]
    total_ = sum(d["miles"] for d in week.values())
    if week[Ld]["label"] == "Long run" and total_ and faster_miles(week.values(), tp) > EASY_SHARE_LIMIT * total_ and any(x[2] == "steady" for x in week[Ld]["steps"]):
        week[Ld]["steps"] = [("d", week[Ld]["miles"], "easy")]
        why.append(f"Long run all easy this week: the sessions already take more than {EASY_SHARE_LIMIT:.0%} of the miles above easy pace, and about four fifths "
                   "of training done easy is the pattern most consistently tied to improvement.")

    # races in this week override the layout around them
    for r in this_races:
        i = r["date"].weekday()
        now_s, full_s = projection(st, c, r["miles"])
        a_race = r["priority"] == "A"
        thru = r["priority"] == "C"
        note = (f"Predicted {hms(now_s)}. Start at {pace(r['miles'] * MI / now_s, c['units'])}/{c['units']} and no faster for the first half."
                + (" Men slow far more than women in the second half of long races, and the fastest men most of all: the patient start is where your time is made."
                   if c.get("sex") == "M" and r["miles"] >= 13 else "")
                + (f" Fuel: {c['race_carbs_g_per_h']} g of carbohydrate an hour." if r["miles"] >= 13 else ""))
        if not a_race:
            note += checkpoint(r, goal, c["units"])
        if thru:
            note += " Run on legs that have not tapered, so the time will undersell your fitness by a little."
        kg = _weight()
        if a_race:
            note += race_day_advice(kg, r["miles"], now_s, bool(young))
        prep = {back: race_eve_advice(r["miles"], back, kg) for back in (1, 2)} if a_race else {}
        wu = 0 if r["miles"] >= 20 else 2
        cd = 1 if wu and not thru else 0       # a train-through race is warm-up and race only: the athlete's choice
        week[i] = {"type": "Race", "label": r["name"], "note": note, "miles": round(r["miles"] + (wu + cd if wu else 0), 3),
                   "steps": ([("d", wu, "easy")] if wu else []) + [("d", r["miles"], None)] + ([("d", cd, "easy")] if wu else [])}
        if thru:
            continue
        for back in range(1, i + 1):
            j = i - back
            if back >= 3 and is_club(week[j]):
                continue
            if a_race:
                opts = {1: ("Easy + strides", [("d", 3, "easy"), ("strides", 4)], 3), 2: ("Rest", None, 0), 3: ("Easy", [("d", 4, "easy")], 4),
                        4: ("Sharpener", [("d", 1.5, "easy"), ("d", 2, "mp" if r["miles"] >= 20 else "hmp" if r["miles"] >= 10 else "10k"), ("d", 1.5, "easy")], 5),
                        5: ("Easy", [("d", 4, "easy")], 4), 6: ("Rest", None, 0)}
                lab, stp, mi_ = opts[back]
                if back not in ({1, 3, 4, 5} if n >= 5 else {1, 3, 4} if n == 4 else {1, 4}):
                    lab, stp, mi_ = "Rest", None, 0   # fewer running days: keep the shakeout and the sharpener
                week[j] = {"type": "Rest" if stp is None else "Key" if lab == "Sharpener" else "Easy", "label": lab, "steps": stp, "miles": mi_,
                           "note": prep.get(back, "")}
            elif back == 1:
                week[j] = {"type": "Easy", "label": "Easy + strides", "steps": [("d", 3, "easy"), ("strides", 4)], "miles": 3}
            elif back == 2 and week[j]["type"] in ("Key", "Long"):
                week[j] = {"type": "Easy", "label": "Easy", "steps": [("d", 4, "easy")], "miles": 4}
        for j in range(i + 1, 7):
            week[j] = {"type": "Rest", "label": "Rest", "steps": None, "miles": 0} if a_race or j == i + 1 else \
                {"type": "Easy", "label": "Easy", "steps": [("d", 4, "easy")], "miles": 4}

    for o in club:
        d_ = week[(Ld + o) % 7]
        if d_["type"] != "Race" and not is_club(d_):
            d_["note"] = ("Give club a miss, or go and run easy: the race is too close. " + (d_.get("note") or "")).strip()
    if any(is_club(d) for d in week.values()):      # a race week with club in it needs no sharpener as well
        for d in week.values():
            if d["label"] == "Sharpener":
                d.update(type="Easy", label="Easy", steps=[("d", 3, "easy")], miles=3)
    if young:      # rounding, and a race week's fixed runs, can take a small week past the limit: the easy runs give the miles back
        racing = any(d["type"] == "Race" for d in week.values())
        others = [d for d in week.values() if d["miles"] and (d["type"] == "Easy" or racing and d["type"] != "Race") and not is_club(d)]
        while others and sum(d["miles"] for d in week.values()) > young["miles"]:
            d = max(others, key=lambda x: x["miles"])
            if d["miles"] > youth.MIN_RUN:
                m = d["miles"] - 0.5
                d.update(type="Easy", label="Easy", miles=m, steps=[("d", m, "easy")])
            else:
                d.update(type="Rest", label="Rest", miles=0, steps=None)
                others.remove(d)
        while sum(1 for d in week.values() if d["miles"]) > youth.RUN_DAYS and any(d["type"] == "Easy" for d in week.values()):
            d = min((d for d in week.values() if d["type"] == "Easy" and d["miles"]), key=lambda x: x["miles"], default=None)
            if d is None:
                break
            d.update(type="Rest", label="Rest", miles=0, steps=None)      # a race on what was a rest day: another day rests instead
        over = sum(d["miles"] for d in week.values()) - young["miles"]
        if over > 0 and week[Ld]["type"] == "Long":      # several club sessions: the long run gives way last
            m = max(half(week[Ld]["miles"] - over - 0.24), youth.MIN_RUN)
            week[Ld].update(steps=[("d", m, "easy")], miles=m)
    for j in c.get("blocked_days") or []:        # a race week's fixed layout (sharpener, shakeout) must not use a day the athlete cannot run
        if 0 <= j <= 6 and week[j]["type"] != "Race" and week[j]["miles"]:
            week[j] = {"type": "Rest", "label": "Rest", "steps": None, "miles": 0, "note": ""}
    if maybe and mode in ("build", "down", "tuneup", "return", "routine") and not this_races_bc:
        # a day the athlete may or may not be free gets an optional easy run on top of the week: the target is met without it, and skipping it costs nothing
        extra = MAYBE_RUN_MILES        # a short run: the extra stays small
        for j in maybe:
            if 0 <= j <= 6 and week[j]["type"] == "Rest" and extra > 0:
                week[j] = {"type": "Easy", "label": "Easy (optional)", "steps": [("d", extra, "easy")], "miles": extra,
                           "note": "A day you marked as maybe. Run it only if you are free and feel fresh; the week's miles do not depend on it, and skipping it counts as nothing missed."}
        why.append("Maybe days get an optional easy run. The long run and the quality sessions are kept to days you are sure of, so a day that falls through never costs the week its key runs.")
    # the second session sits on the midweek session day, after the run: lifting the day before a fast session blunts it, and the day after the
    # long run is two days clear of the next one [P]
    strength = {(Ld + 1) % 7: "Strength A", key1 if k1o not in (None, 1, 6) else (Ld + 4) % 7: "Strength B"} if c["strength"] and mode != "race" and (wtr is None or wtr > 2) else {}
    if strength and wtr is not None and wtr <= min(L["specific_weeks"], 10):
        strength = {(Ld + 1) % 7: "Strength A"}      # one session a week in the last ten weeks keeps the gains at less cost
    days = []
    for i in range(7):
        d = week[i]
        d.update({"date": mon + dt.timedelta(days=i), "strength": strength.get(i, ""), "note": d.get("note", "")})
        if d["steps"]:
            d["steps"] = [x for x in d["steps"] if x[0] != "d" or x[1] > 0]
            d["steps"] = warmup_rest(d) if d["type"] == "Key" and d["label"] != "Aerobic test" else d["steps"]
        days.append(d)
    fuel = None
    if gtype in ("marathon", "half", "ultra") and wtr is not None:
        fuel = 30 if wtr > 27 else 45 if wtr > 18 else 60 if wtr > 10 else 70
        long_i = next((i for i in range(7) if days[i]["type"] == "Long"), None)
        if long_i is not None and days[long_i]["miles"] >= 12:
            days[long_i]["note"] = (days[long_i]["note"] + " " if days[long_i]["note"] else "") + f"Fuel practice: {fuel} g of carbohydrate an hour."
    hilly = goal and goal.get("climb_m") and goal.get("miles") and goal["climb_m"] / goal["miles"] >= 16
    if hilly and specific and mode == "build" and week_no % 3 == 0:
        long_i = next((i for i in range(7) if days[i]["type"] == "Long"), None)
        if long_i is not None:
            days[long_i]["note"] = ("Downhill practice: include 15 to 30 minutes of steady downhill running on a route like the race's. One session "
                                    "protects the legs against downhill damage for weeks after. " + days[long_i]["note"]).strip()
            why.append("Downhill practice on this week's long run: your goal race is hilly, and descending is what damages the legs most in long races.")
    return {"mode": mode, "weeks_to_race": wtr, "goal": goal, "gtype": gtype, "target": target, "total": sum(d["miles"] for d in days),
            "days": days, "why": why, "done": done, "long": max((d["miles"] for d in days), default=0), "away": away_n >= 4 and mode == "down"}


ON_TRACK_PER_4_WEEKS = 0.01      # improvement allowed for between a tune-up race and the goal race: 1% for every four weeks left [C]
ON_TRACK_MOST = 0.04


def checkpoint(r, goal, units="mi"):
    """What a tune-up race has to show for the goal time. Two things: what the goal time is worth at this distance (exponent 1.06, Riegel 1981,
    to 1.08: the lower figure predicts marathons too fast for most recreational runners, Vickers and Vertosick 2016), and the slower time that
    still keeps the goal on track given the weeks of training left after the race. The allowance for those weeks is this project's choice."""
    mins = profile.goal_minutes(goal.get("goal_time")) if goal and goal.get("goal_time") else None
    if not mins or r["date"] >= goal["date"] or not 1 <= r["miles"] < goal["miles"] or goal["miles"] > 30:
        return ""
    least, safe_ = (mins * 60 * (r["miles"] / goal["miles"]) ** e for e in (1.06, 1.08))
    weeks = (goal["date"] - r["date"]).days // 7
    allow = min(ON_TRACK_PER_4_WEEKS * weeks / 4, ON_TRACK_MOST)
    track = least * (1 + allow)
    out = (f" Checkpoint for {goal['goal_time']} at {goal['name']}: that time is worth {hms(safe_)} to {hms(least)} here "
           f"({pace(r['miles'] * MI / safe_, units)} to {pace(r['miles'] * MI / least, units)}/{units}).")
    if weeks >= 4:
        out += (f" With {weeks} weeks of training still to come, {hms(track)} or faster ({pace(r['miles'] * MI / track, units)}/{units}) keeps it on track; "
                "slower than that and the goal time is ahead of your fitness.")
    return out + " The plan resets its paces from the result either way."


def _weight():
    r = db.rows("SELECT weight_kg FROM daily WHERE weight_kg IS NOT NULL ORDER BY date DESC LIMIT 1")
    return r[0]["weight_kg"] if r and 35 <= (r[0]["weight_kg"] or 0) <= 200 else None


def race_eve_advice(miles, back, kg):
    """Carbohydrate before a goal race: loading for the last 36-48 hours before a marathon or longer (Thomas and colleagues, 2016)."""
    if miles >= 20:
        g = f" (about {round(kg * 10 / 50) * 50} g for you)" if kg else ""
        return f"Carbohydrate loading: about 10 g per kg of body weight today{g}, from bread, rice, pasta, potatoes, cereal or juice. Keep fibre and fat low."
    if miles >= 10 and back == 1:
        return "Carbohydrate-rich meals today, nothing new."
    return ""


def race_day_advice(kg, miles=26.2, predicted_s=0, young=False):
    """Race-day reminders that follow the research: caffeine, drinking, painkillers, shoes; for ultras, steady fuelling and sleep.
    Each one is something to have tried in training."""
    mg = f" (about {round(kg * 3 / 25) * 25} mg for you)" if kg else ""
    out = (f" Optional: caffeine at about 3 mg per kg{mg} an hour before, only if you have tried it in training. Drink to thirst, not by schedule."
           " No ibuprofen or similar painkillers before or during" + (": in an ultra trial it raised the rate of kidney injury." if miles > 26.3 else ".") +
           " Race in shoes you have already run in at race pace.")
    if young:      # caffeine has no place in the diet of children and adolescents (American Academy of Pediatrics, 2011)
        out = out[out.index(" Drink to thirst"):]
    if miles > 26.3:
        out += (" Eat from the start and keep eating: at least 30 to 50 g of carbohydrate an hour, more if your gut is trained to it."
                " Start slower than feels necessary: the fastest ultra runners pace most evenly, and the legs, not the lungs, usually decide the end.")
    if predicted_s >= 18 * 3600:
        out += " If you will run through a night, plan short naps of under 30 minutes, and sleep extra in the week before."
    return out


def project(st, pl):
    """State for the following week, assuming this week's plan is run as written."""
    d, nxt = pl["done"], dict(st)
    nxt["monday"] = st["monday"] + dt.timedelta(days=7)
    fast = d["mp_mid"] + d["mp_long"] + d["t_min"] * 60 * st["tp"] / MI
    total, long_ = pl.get("projected_total", pl["total"]), pl.get("projected_long", pl["long"])
    nxt["last_away"] = bool(pl.get("away"))
    nxt["weeks"] = st["weeks"][1:] + [{"start": st["monday"], "mi": total, "runs": sum(1 for x in pl["days"] if x["miles"]),
                                       "long": long_, "fast_mi": fast, "t_min": d["t_min"]}]
    nxt["longest_30d"], nxt["longest_10d"] = max(st["longest_30d"], long_), long_
    nxt["streak"] = min(st.get("streak", 0) + 1, 3)      # each projected week assumes the one before was run as planned
    if (st.get("recovery") or {}).get("level") == "hold":      # how recovery will be in later weeks is not known: a hold lasts the one week
        nxt["recovery"] = {"level": "ok", "steady": [], "flags": []}
    # the same for warning signs: carried forward, they made every later week a recovery week and the plan shrank to the minimum for good
    nxt["flags"], nxt["flags_prev"] = [], st.get("flags") or []
    nxt["prev_t_min"] = max(st["prev_t_min"], d["t_min"])
    nxt["prev_mp_mid"] = max(st["prev_mp_mid"], d["mp_mid"])
    nxt["prev_lthr_mi"] = max(st.get("prev_lthr_mi", 0), d.get("lthr_mi", 0))
    if d["mp_long"]:
        nxt["prev_mp_long"], nxt["last_mp_long"] = max(st["prev_mp_long"], d["mp_long"]), st["monday"] + dt.timedelta(days=6)
    return nxt


# ---------------------------------------------------------------- sick / injured
HOLIDAY_MODES = {
    "rest": "No running",
    "easy": "Easy runs only",
    "easy_long": "Easy runs and the long run",
    "sessions": "Sessions only",
    "sessions_long": "Sessions and the long run",
    "normal": "Train as normal",
}


def _holiday(d, mode):
    """Reshape one planned day for a holiday, according to how the athlete wants to run while away."""
    note = f"Holiday: {HOLIDAY_MODES[mode].lower()}."
    rest = {"type": "Rest", "label": "Holiday", "steps": None, "miles": 0, "strength": "", "note": note}
    if mode == "normal" or d["type"] == "Race":
        return
    d["strength"] = ""
    if mode == "rest":
        d.update(rest)
    elif d["type"] == "Easy":
        d.update(rest) if mode in ("sessions", "sessions_long") else d.update({"note": note})
    elif d["type"] == "Key":
        if mode in ("easy", "easy_long"):
            mi_ = max(half(min(d["miles"], 8) * 0.8), 3)
            d.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_, "note": note})
        else:
            d["note"] = note
    elif d["type"] == "Long":
        if mode in ("easy_long", "sessions_long"):
            d["note"] = note
        elif mode == "easy":
            mi_ = max(half(min(d["miles"] * 0.6, 8)), 3)
            d.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_, "note": note})
        else:
            d.update(rest)


def _travel(d):
    """Reshape one planned day for a work trip: every run is short, easy and optional, and strength is dropped."""
    note = "Work trip or jet lag: optional. Run only if you feel up to it, and keep it easy. Skipping it costs you nothing."
    if d["type"] in ("Rest", "Race"):
        return
    mi_ = max(half(min(d["miles"], 5)), 2)
    d.update({"type": "Easy", "label": "Easy (optional)", "steps": [("d", mi_, "easy")], "miles": mi_, "strength": "", "note": note})


MAYBE_RUN_MILES = 4           # the optional easy run on a day the athlete might be free
EASY_RUN_MILES = 7           # the easy_long recovery mode: every run that is not the long run becomes this many easy miles
RECOVERY_MODES = {
    "easy": "Easy running only",
    "easy_long": f"Easy running at {EASY_RUN_MILES} miles a day, keeping the long run",
    "tendon": "Easy running only, flat and slow (an antibiotic that can affect tendons)",
}
ILLNESS_WINDOW = 14           # days after an illness during which a poor recovery sign eases the long run and the sessions
TENDON_NOTE = ("Flat and slow: no hills and no fast running while you are on it and for some weeks after. Tendon injury, including "
               "Achilles rupture, is a recognised effect of this class of antibiotic. Stop and see a clinician for any tendon pain.")


def episodes(statuses, kinds=("sick",)):
    """Sick (or injured) entries of one kind, with entries that touch or overlap run together as one episode: [(start, end or None)]."""
    spans = sorted((dt.date.fromisoformat(s["start"]), dt.date.fromisoformat(s["end"]) if s["end"] else None) for s in statuses if s["kind"] in kinds)
    out = []
    for a, b in spans:
        if out and out[-1][1] is not None and a <= out[-1][1] + dt.timedelta(days=1):
            out[-1] = (out[-1][0], None if b is None else max(out[-1][1], b))
        elif out and out[-1][1] is None:
            continue
        else:
            out.append((a, b))
    return out


def return_days(off, kind):
    """How many easy days follow an episode that kept you out for `off` days."""
    return min(off + 2, 10) if kind == "sick" else min(2 * off, 14)


def recent_illness(statuses, today):
    """(end date, days since) of an illness that ended in the last ILLNESS_WINDOW days, or None. The day it ends counts as day 0."""
    ended = [b for a, b in episodes(statuses) if b is not None and b <= today]
    if not ended:
        return None
    last = max(ended)
    k = (today - last).days
    return (last, k) if k <= ILLNESS_WINDOW else None


PAIN_SITES = {"foot": "foot or Achilles", "calf": "calf or shin", "knee": "knee", "hip": "hip or glute", "hamstring": "hamstring", "back": "back"}


def pain_state(today, pain):
    """What the pain you tapped after runs says about today: {"active", "recent", "reasons", "note"}.

    A single report is a sign worth a readiness point for two days. Pain on two different days in a week, the latest within the last
    three days, holds the sessions at easy running until three days after the latest report. Pain that comes back at the same site on
    three days in two weeks adds a note to see a physiotherapist. The rule is a pain-monitoring one: carrying on is acceptable while pain
    is mild and settles by the next morning, and not when it keeps returning (Silbernagel and colleagues, 2007)."""
    def reports(days):
        lo = (today - dt.timedelta(days=days - 1)).isoformat()
        return {d: v for d, v in (pain or {}).items() if lo <= d <= today.isoformat() and v in PAIN_SITES}
    week, fortnight = reports(7), reports(14)
    latest = max(week, default=None)
    gap = (today - dt.date.fromisoformat(latest)).days if latest else None
    sites = sorted({PAIN_SITES[v] for v in week.values()})
    active = len(week) >= 2 and gap <= 2
    recent = bool(latest) and gap <= 1 and not active
    reasons = []
    if active:
        reasons.append(f"you reported pain on {len(week)} days in the last week ({', '.join(sites)})")
    elif recent:
        reasons.append(f"you reported {PAIN_SITES[week[latest]]} pain after your run {'today' if gap == 0 else 'yesterday'}")
    note = None
    counts = {}
    for v in fortnight.values():
        counts[v] = counts.get(v, 0) + 1
    for site, n in counts.items():
        if n >= 3:
            note = (f"{PAIN_SITES[site].capitalize()} pain has come back on {n} days in two weeks. "
                    "Pain that keeps returning, is there when you wake, or changes how you run is worth a physiotherapist's look.")
    return {"active": active, "recent": recent, "reasons": reasons, "note": note}


def illness_signs(r, today, statuses):
    """Why, this morning, a recent illness is not yet behind you: the readiness signs, plus a resting heart rate well above your normal.

    Only inside the window after an illness. A single morning's resting heart rate is a noisy reading, so on its own it is not acted on
    outside that window (see readiness); here the cost of being wrong is small and the risk of a relapse is what is being avoided."""
    if not recent_illness(statuses, today):
        return []
    signs = list(r["reasons"]) if r["points"] >= 1 else []
    rhr, base = r.get("rhr"), (r.get("normal") or {}).get("rhr")
    if rhr and base and rhr - base >= 4 and not any("resting heart rate" in x for x in signs):
        signs.append(f"your resting heart rate this morning is {rhr:.0f}, {rhr - base:.0f} above your normal {base:.0f}")
    return signs


def _recovering(d, mode):
    """Reshape one planned day while recovering: sessions become easy running and the long run is shortened."""
    note = "On treatment or easing back: easy running only." + (" " + TENDON_NOTE if mode == "tendon" else "")
    if d["type"] in ("Rest", "Race"):
        return
    d["strength"] = ""
    if str(d["label"]).endswith("(optional)"):
        d["note"] = note + " Optional: run it only if you are free."      # a maybe day stays optional and short, whatever the recovery mode
        return
    if mode == "easy_long":
        if d["type"] == "Long":
            d.update({"type": "Long", "label": "Long run", "steps": [("d", d["miles"], "easy")], "note": note})   # kept at its length, all easy
        else:
            d.update({"type": "Easy", "label": "Easy", "steps": [("d", EASY_RUN_MILES, "easy")], "miles": EASY_RUN_MILES, "note": note})
        return
    if d["type"] == "Easy":
        d["note"] = note
    elif d["type"] == "Key":
        mi_ = max(half(min(d["miles"], 8) * 0.8), 3)
        d.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_, "note": note})
    elif d["type"] == "Long":
        mi_ = max(half(min(d["miles"] * 0.6, 8)), 3)
        d.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_, "note": note})


QUINOLONE = re.compile(r"quinolone|cipro|levoflox|levaquin|moxiflox|avelox|oflox|norflox|enoxacin|gemiflox", re.I)
QUINOLONE_DAYS = 60       # tendon rupture risk is highest in the first weeks and still raised at 60 to 90 days (Danish case-control, hazard ratio 3.6 at 60 days, 2.7 at 90)


def _quinolone_window(d, statuses):
    """Is this day within 60 days after a course of a fluoroquinolone antibiotic named in a sick, injured or recovering note?"""
    return any(s["kind"] in ("sick", "injured", "recovering") and s.get("end") and QUINOLONE.search(s.get("note") or "")
               and dt.date.fromisoformat(s["end"]) < d["date"] <= dt.date.fromisoformat(s["end"]) + dt.timedelta(days=QUINOLONE_DAYS) for s in statuses)


def _away(d, statuses):
    """Is this day spent away from the long run: on a work trip, or on a holiday that does not keep the long run?"""
    for s in statuses:
        if (s["kind"] == "travel" or (s["kind"] == "holiday" and s.get("mode") not in ("easy_long", "sessions_long", "normal"))) \
                and dt.date.fromisoformat(s["start"]) <= d["date"] and (not s["end"] or d["date"] <= dt.date.fromisoformat(s["end"])):
            return True
    return False


def _busy(d, statuses):
    """Is this day given up to work: the athlete said they cannot run?"""
    return any(s["kind"] == "busy" and dt.date.fromisoformat(s["start"]) <= d["date"]
               and (not s["end"] or d["date"] <= dt.date.fromisoformat(s["end"])) for s in statuses)


def _blocked(d, statuses):
    """Can nothing be moved onto this day: away, or too busy with work?"""
    return _away(d, statuses) or _busy(d, statuses)


def _busy_rest(d):
    """A day given up to work is a rest day. The run is not made up later."""
    if d["type"] in ("Rest", "Race"):
        return
    d.update({"type": "Rest", "label": "Work: no run", "steps": None, "miles": 0, "strength": "",
              "note": "Too busy with work, so no run. The rest of the week is rebuilt around it, and the miles are not made up."})


def _unwell(d, statuses):
    return any(s["kind"] in ("sick", "injured") and dt.date.fromisoformat(s["start"]) <= d["date"]
               and (not s["end"] or d["date"] <= dt.date.fromisoformat(s["end"])) for s in statuses)


def _shift_week(days, d, pick, statuses, keys):
    """The long run moves to the day before: the week's rest day goes, and the days from it to the long run each move a day earlier.

    That keeps the week's shape (two sessions and a long run, each apart from the next) with the rest day on the day away. Used when the
    first rest day is before the new long run, every day between is at home, and the day after the rest day is an easy run.
    """
    i, j = days.index(d), days.index(pick)
    r = next((k for k in range(i) if days[k]["type"] == "Rest"), None)
    if j != i - 1 or r is None or r + 1 >= i or days[r + 1]["type"] != "Easy":
        return False
    if any(_blocked(e, statuses) or _unwell(e, statuses) for e in days[r:i]):
        return False
    if any(is_club(e) for e in days[r:i + 1]):      # club is on its own day whatever the rest of the week does
        return False
    items = [{k: e[k] for k in keys} for e in days[r:i + 1]]
    for e, item in zip(days[r:i + 1], items[1:] + items[:1], strict=True):
        e.update(item)
    pick["note"] = (pick["note"] + " " if pick["note"] else "") + f"Moved from {d['date']:%A}, when you are away."
    return True


def separate_hard_days(days):
    """Whatever has changed the week, no two hard days (a quality session, the long run or a race) are left side by side.

    The later quality session becomes an easy run. A race and the long run never move. This is the last check on every week, so a new
    way of reshaping the week cannot leave hard days together.
    """
    for a, b in zip(days, days[1:], strict=False):
        if a["type"] in ("Key", "Long", "Race") and b["type"] == "Key" and not is_club(b) and (b["date"] - a["date"]).days == 1:
            mi_ = max(half(min(b["miles"], 6)), 3)
            b.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_,
                      "note": f"Eased from {b['label'].lower()}: it fell the day after a hard day, and hard days are kept apart."})
        elif a["type"] == "Key" and not is_club(a) and b["type"] in ("Long", "Race") and (b["date"] - a["date"]).days == 1:
            mi_ = max(half(min(a["miles"], 6)), 3)
            a.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_,
                      "note": f"Eased from {a['label'].lower()}: the {b['type'].lower()} is the next day, and hard days are kept apart."})
    return days


def keep_long_run(days, statuses):
    """A long run that falls on a day away is moved to a day at home in the same week, so the week keeps its long run.

    The other weekend day is preferred (Sunday's long run goes to Saturday), then the nearest day, the day before first. The easy or
    rest day it replaces takes the long run's place on the day away. Only an easy or rest day is used. A quality session on the day before or after the new long run becomes an easy run, so hard days stay apart.
    """
    for d in days:
        if d["type"] != "Long" or not _blocked(d, statuses):
            continue
        homes = [e for e in days if e["type"] in ("Easy", "Rest") and not _blocked(e, statuses) and not _unwell(e, statuses)]
        if not homes:
            continue
        pick = min(homes, key=lambda e: (e["date"].weekday() < 5, abs((e["date"] - d["date"]).days), e["date"] > d["date"]))
        keys = ("type", "label", "steps", "miles", "note")
        if _shift_week(days, d, pick, statuses, keys):
            return days
        away_, home_ = {k: d[k] for k in keys}, {k: pick[k] for k in keys}
        d.update(home_)
        pick.update(away_)
        pick["note"] = (pick["note"] + " " if pick["note"] else "") + f"Moved from {d['date']:%A}, when you are away."
        for e in days:      # a quality session the day before or after would leave the long run on tired legs: it becomes an easy run
            if e["type"] == "Key" and not is_club(e) and abs((e["date"] - pick["date"]).days) == 1:
                mi_ = max(half(min(e["miles"], 6)), 3)
                e.update({"type": "Easy", "label": "Easy", "steps": [("d", mi_, "easy")], "miles": mi_,
                          "note": f"Eased from {e['label'].lower()}: the long run is moved next to it, and hard days are kept apart."})
        break
    return days


def keep_sessions(days, statuses):
    """A quality session that falls on a day given up to work moves to the nearest easy day at home that has no hard day beside it.

    No easy day to take it means the session is dropped for the week, because it is not squeezed in beside a hard day. The easy run it
    replaces is not made up.
    """
    for d in days:
        if d["type"] != "Key" or is_club(d) or not _busy(d, statuses):
            continue
        hard = ("Key", "Long", "Race")
        homes = [e for e in days if e["type"] == "Easy" and not _blocked(e, statuses) and not _unwell(e, statuses)
                 and not any(f["type"] in hard and abs((f["date"] - e["date"]).days) == 1 for f in days if f is not d)]
        if not homes:
            continue
        pick = min(homes, key=lambda e: (abs((e["date"] - d["date"]).days), e["date"] > d["date"]))
        keys = ("type", "label", "steps", "miles", "note")
        away_, home_ = {k: d[k] for k in keys}, {k: pick[k] for k in keys}
        d.update(home_)
        pick.update(away_)
        pick["note"] = (pick["note"] + " " if pick["note"] else "") + f"Moved from {d['date']:%A}, when you are too busy to run."
    return days


def apply_status(days, statuses, blocked=()):
    """Overlay sick, injured, recovering, holiday, work-trip and too-busy periods on planned days.

    Sick or injured: rest while unwell, then easy running for a return period. Entries that touch are one episode, so a week written as
    two entries does not get two short returns. Recovering: easy running only, for as long as it is switched on. Holiday: the
    athlete's chosen way of running while away.
    """
    spans = {"sick": episodes(statuses, ("sick",)), "injured": episodes(statuses, ("injured",))}
    keep_long_run(days, statuses)
    keep_sessions(days, statuses)
    for d in days:
        if _quinolone_window(d, statuses):
            _recovering(d, "tendon")
        for s in statuses:
            if s["kind"] in ("holiday", "recovering", "travel", "busy"):
                start = dt.date.fromisoformat(s["start"])
                end = dt.date.fromisoformat(s["end"]) if s["end"] else None
                if d["date"] >= start and (end is None or d["date"] <= end):
                    if s["kind"] == "holiday":
                        _holiday(d, s.get("mode") if s.get("mode") in HOLIDAY_MODES else "easy")
                    elif s["kind"] == "travel":
                        _travel(d)
                    elif s["kind"] == "busy":
                        _busy_rest(d)
                    else:
                        _recovering(d, s.get("mode") if s.get("mode") in RECOVERY_MODES else "easy")
        for kind, word in (("sick", "Sick"), ("injured", "Injured")):
            for start, end in spans[kind]:
                if d["date"] >= start and (end is None or d["date"] <= end):
                    d.update({"type": "Rest", "label": f"{word}: no running", "steps": None, "miles": 0, "strength": "",
                              "note": "Rest until you are well." if kind == "sick" else "No running until it is pain-free to walk briskly and hop. See a clinician if it is not improving."})
                elif end and d["date"] > end:
                    off = (end - start).days + 1
                    back = return_days(off, kind)
                    k = (d["date"] - end).days
                    if k <= back and d["type"] != "Rest":
                        mi_ = max(half(min(d["miles"], 10) * (0.5 + 0.4 * k / back)), 2)
                        d.update({"type": "Easy", "label": "Return: easy", "steps": [("d", mi_, "easy")], "miles": mi_,
                                  "note": f"Day {k} of {back} back after being {word.lower()}. Easy only; stop if symptoms return."})
    _fill_easy_long(days, statuses, blocked)
    separate_hard_days(days)
    return days


def _fill_easy_long(days, statuses, blocked):
    """The easy_long recovery mode wants a run on every day that is not blocked, up to six a week. The planner drops easy days when the
    week's target is too small to give each one the usual minimum, so a rest day inside the period that is not blocked becomes an easy run."""
    def active(d):
        return any(s["kind"] == "recovering" and s.get("mode") == "easy_long" and dt.date.fromisoformat(s["start"]) <= d["date"]
                   and (not s.get("end") or d["date"] <= dt.date.fromisoformat(s["end"])) for s in statuses)
    runs = sum(1 for d in days if (d["miles"] or 0) > 0)
    for d in days:
        if runs >= 6:
            break
        if d["type"] == "Rest" and d["label"] == "Rest" and active(d) and d["date"].weekday() not in blocked and not _unwell(d, statuses):
            d.update({"type": "Easy", "label": "Easy", "steps": [("d", EASY_RUN_MILES, "easy")], "miles": EASY_RUN_MILES, "strength": "",
                      "note": "On treatment or easing back: easy running only."})
            runs += 1


# ---------------------------------------------------------------- daily readiness
def _z(value, base, floor):
    """How unusual `value` is against the athlete's own recent values, in standard deviations."""
    if value is None or len(base) < 14:
        return None, None
    m = mean(base)
    return (value - m) / max(statistics.pstdev(base), floor), m


def what_if_sleep(today, c):
    """How tonight's sleep would change tomorrow morning's session, or None when nothing is learned.

    Runs the same readiness rules for tomorrow with different hours of sleep and finds where they start to ease paces and where they
    turn a hard session into an easy run. Nothing is stored. Returns {"normal", "eases_below", "easy_below"} in hours (a bound is
    None when no amount of sleep reaches it, or the rules already ease tomorrow whatever you sleep).
    """
    tomorrow = today + dt.timedelta(days=1)
    key = tomorrow.isoformat()
    base = readiness(today, c, learn=False)
    n = (base.get("normal") or {}).get("sleep_h")
    if not n:
        return None
    dyn = c.get("readiness_response", 50)
    need_easy = 3 + round((100 - dyn) / 25)

    def points(h):
        return readiness(tomorrow, c, learn=False, override={key: {"sleep_h": h}})["points"]
    if points(n) >= 1:
        return {"normal": n, "eases_below": None, "easy_below": None, "already": True}
    eases = easy = None
    h = round(n * 4) / 4
    while h >= 3.0:
        p = points(h)
        if eases is None and p >= 1:
            eases = h + 0.25
        if easy is None and p >= need_easy:
            easy = h + 0.25
        if eases is not None and easy is not None:
            break
        h -= 0.25
    return {"normal": n, "eases_below": eases, "easy_below": easy, "already": False}


HRV_BASELINE_NIGHTS = 28       # HRV eases nothing until this many valid nights set the athlete's normal
NAP_MIN, NAP_FULL = 20, 60     # minutes asleep in a nap that take one, and two, points off a short night (principle 127) [P]
NAP_INERTIA = 30               # minutes after a nap before hard running: grogginess on waking (Hilditch and colleagues, 2017)


def todays_nap(day, row, now=None):
    """The naps of `day` that came before its first run (all of them when nothing has been run yet), as
    {"min", "end", "fresh"} or None. `fresh` is set when the last one ended under NAP_INERTIA minutes before `now`."""
    try:
        naps = json.loads((row or {}).get("naps") or "[]")
    except ValueError:
        return None
    first = db.rows("SELECT MIN(start) AS s FROM activities WHERE sport='running' AND date=?", (day.isoformat(),))
    ran = ((first[0]["s"] if first else None) or "")[11:16]
    naps = [n for n in naps if isinstance(n, list) and len(n) == 3 and (not ran or n[1] <= ran)]
    mins = sum(n[2] for n in naps)
    if mins < NAP_MIN:
        return None
    end = max(n[1] for n in naps)
    fresh = False
    if now and not ran and now.date() == day:
        h, m = (int(x) for x in end.split(":"))
        fresh = 0 <= (now.hour * 60 + now.minute) - (h * 60 + m) < NAP_INERTIA
    return {"min": mins, "end": end, "fresh": fresh}


def readiness(today, c, learn=True, override=None):
    """How recovered the athlete is this morning, and how much to ease today's fast running.

    Each marker is read over the window the research supports (see PRINCIPLES.md):
      - Sleep: last night on its own. A single short night does reduce endurance performance the next day (Lopes et al. 2023;
        Craven et al. 2022). A run of short nights also counts, as a 3-night average, because sleep debt builds.
      - HRV and resting heart rate: a 7-day average against the athlete's own 60-day normal range. One night's reading is too noisy
        to act on (Plews et al. 2012, 2013); a shift of half the athlete's normal spread is the smallest change treated as real.
    """
    rows = {r["date"]: r for r in db.rows("SELECT * FROM daily WHERE date>=?", ((today - dt.timedelta(days=68)).isoformat(),))}
    for d, vs in (override or {}).items():       # a what-if: these readings stand in for the real ones (see what_if_sleep)
        rows[d] = {**rows.get(d, {}), **vs}
    now = rows.get(today.isoformat()) or {}

    def vals(key, a, b):
        """Values from `a` to `b` days ago (0 = this morning)."""
        return [v for v in ((rows.get((today - dt.timedelta(days=i)).isoformat()) or {}).get(key) for i in range(a, b)) if v]

    def normal(key, sd_floor, skip):
        """(average, spread) over the 60 days before the last `skip` days, or None with too little data: two weeks, and for HRV four
        weeks of valid nights, since a night-to-night measure needs a longer baseline before its spread means anything (Plews 2013)."""
        base = vals(key, skip, skip + 60)
        return (mean(base), max(statistics.pstdev(base), sd_floor)) if len(base) >= (HRV_BASELINE_NIGHTS if key == "hrv" else 14) else None

    sleep, score, hrv, rhr = now.get("sleep_h"), now.get("sleep_score"), now.get("hrv"), now.get("rhr")
    if sleep is None and hrv is None and score is None and not vals("hrv", 1, 4):
        return {"level": "unknown", "slow": 0.0, "points": 0, "reasons": ["No sleep or HRV data for the last few nights. Sync your watch."],
                "sleep_h": None, "sleep_score": None, "hrv": None, "rhr": rhr, "fresh": None, "normal": {}, "week": {}}
    pts, reasons, lost, norm, week = 0, [], 0.0, {}, {}

    # ---- HRV and resting heart rate: 7-day average against the normal range
    n, recent = normal("hrv", 3.0, 7), vals("hrv", 0, 7)
    hrv_nights = len(vals("hrv", 7, 67))
    if n and len(recent) >= 4:
        base, sd = n
        m7 = mean(recent)
        z = (m7 - base) / sd
        norm["hrv"], week["hrv"] = round(base), round(m7)
        lost += min(max(-z, 0) * 16, 30)
        if z <= -1:
            pts += 2
            reasons.append(f"your 7-day HRV is {m7:.0f}, below your normal range (about {base - sd:.0f}–{base + sd:.0f})")
        elif z <= -0.5:
            pts += 1
            reasons.append(f"your 7-day HRV is {m7:.0f}, drifting below your normal {base:.0f}")
    n, recent = normal("rhr", 1.5, 7), vals("rhr", 0, 7)
    if n and len(recent) >= 4:
        base, m7 = n[0], mean(recent)
        norm["rhr"], week["rhr"] = round(base), round(m7)
        lost += min(max(m7 - base, 0) * 4, 20)
        if m7 - base >= 5:
            pts += 2
            reasons.append(f"your 7-day resting heart rate is {m7:.0f}, {m7 - base:.0f} above your normal")
        elif m7 - base >= 3:
            pts += 1
            reasons.append(f"your 7-day resting heart rate is {m7:.0f}, {m7 - base:.0f} above your normal")

    # ---- overnight breathing rate: a sustained rise on the 7-day average counts only when HRV or resting heart rate already agrees, because
    # breathing rate alone is not specific (Renteria and colleagues, 2024); the point is this project's choice (principle 119) [P]
    n, recent = normal("resp", 0.4, 7), vals("resp", 0, 7)
    if n and len(recent) >= 4:
        base, sd = n
        m7 = mean(recent)
        norm["resp"], week["resp"] = round(base, 1), round(m7, 1)
        if pts > 0 and (m7 - base) / sd >= 1:
            pts += 1
            lost += 4
            reasons.append(f"your breathing rate asleep is up to {m7:.1f} a minute, from your normal {base:.1f}")

    # ---- sleep: last night on its own, and the last three nights together
    sp, lost0 = 0, lost
    n = normal("sleep_h", 0.5, 1)
    if sleep is not None:
        short = (n[0] - sleep) if n else 0.0
        if n:
            norm["sleep_h"] = round(n[0], 1)
            lost += min(max(short, 0) * 12, 25)
        if sleep < 5 or short >= 2:
            sp += 2
            lost += 8 if sleep < 5 else 0
            reasons.append(f"only {sleep:.1f} h of sleep last night" + (f", against your normal {n[0]:.1f}" if n else ""))
        elif short >= 1:
            sp += 1
            reasons.append(f"{sleep:.1f} h of sleep last night, an hour or more under your normal {n[0]:.1f}")
    n3, last3 = normal("sleep_h", 0.5, 3), vals("sleep_h", 0, 3)
    if n3 and len(last3) >= 2:
        week["sleep_h"] = round(mean(last3), 1)
        lost += min(max(n3[0] - mean(last3), 0) * 8, 15)
        if n3[0] - mean(last3) >= 1.0 and sp < 2:
            sp += 1
            reasons.append(f"you have averaged {mean(last3):.1f} h of sleep over 3 nights, an hour or more under your normal {n3[0]:.1f}")
    n = normal("sleep_score", 6.0, 1)
    if n and score:
        base, sd = n
        norm["sleep_score"] = round(base)
        lost += min(max(base - score, 0) * 0.6, 20)
        if base - score >= 2 * sd:
            sp += 2
            reasons.append(f"last night's sleep score was {score:.0f}, far below your normal {base:.0f}")
        elif base - score >= sd and sp == 0:
            sp += 1
            reasons.append(f"last night's sleep score was {score:.0f}, below your normal {base:.0f}")
    sp = min(sp, 2)                  # length, score and the 3-night average all describe sleep, so sleep counts for at most 2

    # ---- a nap today, before the run: a daytime nap after a short night improved physical performance and lowered fatigue (Mesas and
    # colleagues, 2023; Waterhouse and colleagues, 2007). It makes up for sleep only, so it can take off the sleep points and nothing else,
    # and it never makes a normal day harder. 20 minutes asleep take off one point, an hour two (principle 127) [P]
    nap = todays_nap(today, now, dt.datetime.now()) if not override else None
    if nap and sp:
        cut = min(sp, 2 if nap["min"] >= NAP_FULL else 1)
        sp -= cut
        lost -= min(lost - lost0, 10 * cut)
        nap["points"] = cut
        reasons.append(f"you napped {nap['min']} minutes today (woke {nap['end']}), which makes up for "
                       + ("the short sleep" if not sp else "some of the short sleep")
                       + (": give it half an hour before you run hard" if nap["fresh"] else ""))
    pts += sp

    # ---- jet lag: a time-zone change of two hours or more in the watch's own record, followed until the body clock has caught up.
    # Lasts about a day per zone and is worse eastward (Lee and Galvez, 2012); the points are this project's choice (principle 54c).
    jl = jetlag.state(today)
    if jl:
        pts += jl["points"]
        lost += 6 * jl["points"]
        reasons.append(jl["reason"])

    # ---- illness watch: resting heart rate, breathing rate and HRV, two of three the wrong way over three nights (principle 118). An easy day
    # costs little and training through an illness costs a lot, so the day is made at least a red one: easy running, no session [P]
    ill = recovery.illness(rows, today)
    if ill["on"]:
        lost += 6 * max(0, 3 - pts)
        pts = max(pts, 3)
        reasons.append(ill["reason"])

    # ---- walking: a long day on your feet is load the plan did not schedule. Counted against a fixed figure, not only against the
    # runner's own normal, so that someone who always walks a lot still has it counted (the figure is this project's choice) [C]
    yday = today - dt.timedelta(days=1)
    walked = offrun_steps(yday, today).get(yday.isoformat())
    if walked and walked >= WALK_HEAVY_STEPS:
        pts += 1
        lost += 5
        reasons.append(f"you walked about {walked * STEP_M / MI:.0f} miles yesterday on top of your running ({walked:,.0f} steps)")

    # ---- how recent runs felt, as rated on the watch: self-reported measures track the response to training at least as well as
    # device measures (Saw and colleagues, 2016). Nothing is typed in; the rating is read only when the runner gave one on the watch.
    since = (today - dt.timedelta(days=4)).isoformat()
    rated = db.rows("SELECT date,feel,rpe FROM activities WHERE sport='running' AND date>=? AND date<=? AND (feel IS NOT NULL OR rpe IS NOT NULL) ORDER BY date DESC",
                    (since, today.isoformat()))
    rough = [r for r in rated if r["rpe"] is not None and r["rpe"] >= 90]    # effort 9 or 10; a "weak" feel alone is not counted (principle 92)
    # the same one-tap rating given in the app counts exactly as a very hard effort on the watch does, and only "wrecked" does
    felt = db.get("felt") or {}
    on_watch = {r["date"] for r in rough}
    rough += [{"date": d, "rpe": 100} for d, v in felt.items() if v == "wrecked" and since <= d <= today.isoformat() and d not in on_watch]
    rough.sort(key=lambda r: r["date"], reverse=True)
    if rough:
        latest = (today - dt.date.fromisoformat(rough[0]["date"])).days
        if len(rough) >= 2 or latest <= 1:
            fp = 2 if len(rough) >= 2 else 1
            pts += fp
            lost += 10 * fp
            reasons.append(f"you rated {'two recent runs' if len(rough) >= 2 else 'your last run'} as a very hard effort (on your watch or in the app)")
    ps = pain_state(today, db.get("pain") or {})
    if ps["reasons"]:
        pts += 2 if ps["active"] else 1
        lost += 12 if ps["active"] else 6
        reasons += ps["reasons"]
    # which way each reading is going: the last 7 days against the 7 before, counted as a move only when it is half the athlete's usual
    # spread (the smallest change treated as real, principle 50); sleep needs 15 minutes
    trend = {}
    for key, floor in (("hrv", 3.0), ("rhr", 1.5), ("sleep_h", 0.5)):
        a, b = vals(key, 0, 7), vals(key, 7, 14)
        if len(a) >= 4 and len(b) >= 4:
            n = normal(key, floor, 7)
            step = 0.25 if key == "sleep_h" else 0.5 * (n[1] if n else floor)
            d = mean(a) - mean(b)
            trend[key] = {"now": round(mean(a), 1), "prev": round(mean(b), 1), "change": round(d, 1),
                          "dir": "up" if d >= step else "down" if d <= -step else "flat"}
    per = ((db.get("model") or {}).get("slow_per_point") or {}).get("value", 0.012) if learn else 0.012
    return {"level": "green" if pts == 0 else "amber" if pts <= 2 else "red", "slow": min(pts, 4) * per, "points": pts,
            "reasons": reasons or ["Last night's sleep was normal for you, and your 7-day HRV and resting heart rate are in your normal range."],
            "sleep_h": sleep, "sleep_score": score, "hrv": hrv, "rhr": rhr, "fresh": round(max(35, 100 - lost)), "normal": norm, "week": week, "trend": trend,
            "jetlag": jl, "nap": nap,
            "hrv_building": {"nights": hrv_nights, "needed": HRV_BASELINE_NIGHTS} if not norm.get("hrv") and (hrv or vals("hrv", 0, 7)) else None}
