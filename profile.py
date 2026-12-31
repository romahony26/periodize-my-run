"""Describe the athlete from their whole Garmin history, and derive personal limits.

Works from the activity list alone (one row per activity), so it can use
every year on the account without downloading every file.
"""
import datetime as dt

import db
import youth

MI = 1609.344


def weekly_miles(runs):
    """{monday: miles} for every week from the first run to the last."""
    out = {}
    for r in runs:
        d = dt.date.fromisoformat(r["date"])
        out.setdefault(d - dt.timedelta(days=d.weekday()), 0.0)
        out[d - dt.timedelta(days=d.weekday())] += (r["dist_m"] or 0) / MI
    if not out:
        return {}
    m, last = min(out), max(out)
    while m <= last:
        out.setdefault(m, 0.0)
        m += dt.timedelta(days=7)
    return dict(sorted(out.items()))


def best_block(wk, since, n=8):
    vals = [v for k, v in wk.items() if k >= since]
    return max((sum(vals[i:i + n]) / n for i in range(max(len(vals) - n + 1, 1))), default=0.0) if vals else 0.0


BLOCK, FOLLOW = 8, 6      # an 8-week block counts as proven if the 6 weeks after it held up


def proven_block(wk, since, excused=(), hurt=(), n=BLOCK, dated=False):
    """Highest n-week average since `since` that was not followed by a breakdown.

    A breakdown is two weeks in a row under 35% of the block's average within the FOLLOW weeks after it, or a day in `hurt`
    (recorded as sick or injured) in that time. A low week within two weeks of a day in `excused` (a race or a very long run,
    or a holiday) is planned rest, not a breakdown. Blocks too recent to have FOLLOW weeks after them are not yet proven.
    """
    ks, vals = list(wk), list(wk.values())
    week = dt.timedelta(days=7)
    best, end = 0.0, None
    for i in range(len(vals) - n - FOLLOW + 1):
        if ks[i] < since:
            continue
        avg = sum(vals[i:i + n]) / n
        if avg <= best:
            continue
        after = list(zip(ks[i + n:i + n + FOLLOW], vals[i + n:i + n + FOLLOW], strict=True))
        low = [v < 0.35 * avg and not any(k - 2 * week <= e < k + week for e in excused) for k, v in after]
        if any(a and b for a, b in zip(low, low[1:], strict=False)) or any(after[0][0] <= h < after[-1][0] + week for h in hurt):
            continue
        best, end = avg, ks[i + n - 1]
    return (best, end) if dated else best


def derive(today=None):
    today = today or dt.date.today()
    runs = db.rows("SELECT * FROM activities WHERE sport='running' AND date!='' AND dist_m>0 ORDER BY date")
    if not runs:
        return None
    wk = weekly_miles(runs)
    y1, y3 = today - dt.timedelta(days=365), today - dt.timedelta(days=3 * 365)
    recent = [v for k, v in wk.items() if today - dt.timedelta(weeks=8) <= k < today - dt.timedelta(days=today.weekday())]
    recent8 = sum(recent) / len(recent) if recent else 0.0
    best8_3y = best_block(wk, y3)
    best8_all = best_block(wk, dt.date.min)
    # what the body has shown it can hold: blocks that were not followed by a breakdown
    excused = [dt.date.fromisoformat(r["date"]) for r in runs if (r["dist_m"] or 0) >= 20 * MI]
    excused += [dt.date.fromisoformat(r["date"]) for r in db.rows("SELECT date FROM results WHERE dist_m>=21000 AND date!=''")]
    hurt = []
    for s in db.rows("SELECT kind,start,end FROM status"):
        if s["kind"] == "recovering":        # still running, only easier: neither a break nor an excuse
            continue
        a, b = dt.date.fromisoformat(s["start"]), dt.date.fromisoformat(s["end"]) if s["end"] else today
        (excused if s["kind"] in ("holiday", "travel", "busy") else hurt).extend(a + dt.timedelta(days=i) for i in range(0, max((b - a).days, 0) + 1, 7))
    proven8_3y = proven_block(wk, y3, excused, hurt)
    proven8_all, proven8_all_end = proven_block(wk, dt.date.min, excused, hurt, dated=True)

    # maximum heart rate from the last three years, ignoring one-off sensor spikes
    peaks = sorted((r["max_hr"] for r in runs if r["max_hr"] and r["date"] >= y3.isoformat() and (r["timer_s"] or 0) > 900 and r["max_hr"] < 215), reverse=True)
    need = max(8, round(0.012 * len(peaks)))   # a level reached on about 1 run in 80; wrist sensors spike higher than that now and then
    hrmax = round(peaks[need - 1]) if len(peaks) >= need else (round(peaks[-1]) if peaks else None)

    def best(lo, hi, since=None):
        c = [r for r in runs if lo <= (r["dist_m"] or 0) <= hi and r["timer_s"] and (since is None or r["date"] >= since.isoformat())]
        b = min(c, key=lambda r: r["timer_s"] / r["dist_m"], default=None)
        return {"time_s": b["timer_s"] * ((lo + hi) / 2) / b["dist_m"] if False else b["timer_s"], "date": b["date"], "dist_m": b["dist_m"]} if b else None

    def best_split(col, since=None):
        c = [r for r in runs if r[col] and (since is None or r["date"] >= since.isoformat())]
        b = min(c, key=lambda r: r[col], default=None)
        return {"time_s": b[col], "date": b["date"]} if b else None

    bests = {
        "5k": {"all": best_split("best5k"), "year": best_split("best5k", y1)},
        "10k": {"all": best_split("best10k"), "year": best_split("best10k", y1)},
        "half": {"all": best(21000, 21600), "year": best(21000, 21600, y1)},
        "marathon": {"all": best(42000, 43000), "year": best(42000, 43000, y1)},
    }
    dates = [dt.date.fromisoformat(r["date"]) for r in runs]
    gaps = [(a, b) for a, b in zip(dates, dates[1:], strict=False) if (b - a).days >= 14 and b >= y3]
    prof = {
        "first_run": runs[0]["date"], "runs": len(runs), "miles": sum((r["dist_m"] or 0) for r in runs) / MI,
        "years": (today - dates[0]).days / 365.25, "recent8": recent8, "best8_3y": best8_3y, "best8_all": best8_all,
        "proven8_3y": proven8_3y, "proven8_all": proven8_all, "proven8_all_end": proven8_all_end.isoformat() if proven8_all_end else None, "proven8_year": proven_block(wk, y1, excused, hurt),
        "weeks_unbroken": unbroken(dates, today),
        "longest_year": max(((r["dist_m"] or 0) / MI for r in runs if r["date"] >= y1.isoformat()), default=0.0),
        "runs_per_week": sum(1 for r in runs if r["date"] >= (today - dt.timedelta(weeks=8)).isoformat()) / 8,
        "hrmax_observed": hrmax, "bests": bests,
        "layoffs_3y": [{"from": a.isoformat(), "to": b.isoformat(), "days": (b - a).days} for a, b in gaps],
    }
    db.put("profile", prof)
    return prof


def unbroken(dates, today):
    """Whole weeks since the last gap of 7 or more days without a run (a gap that long costs fitness: Feely and colleagues, 2022)."""
    last = today
    for d in reversed(dates):
        if (last - d).days >= 8:
            break
        last = d
    return (today - last).days // 7


def faded_all(prof, p3, pall):
    """The all-time proven block, faded if it ended more than 3 years ago (see peak_from). Unchanged when its date is not known."""
    if prof.get("proven8_all_end") and pall > p3:
        years = (dt.date.today() - dt.date.fromisoformat(prof["proven8_all_end"])).days / 365.25
        return p3 + (pall - p3) * max(0.0, 1 - max(years - 3, 0) / 5)
    return pall


def peak_from(prof):
    """Peak week from what was held without breaking down, not from the recent average: (miles, the reason in words)."""
    p3, pall = prof.get("proven8_3y"), prof.get("proven8_all")
    if p3 is None:                       # a profile stored before this rule
        p3 = pall = prof["best8_3y"]
    if not pall:                         # too little history for a proven block yet
        return max(prof["recent8"] * 1.25, 20), "125% of your last 8 weeks (no 8-week block with 6 sound weeks after it yet)"
    # an old peak counts in full for 3 years after its block ended, then fades over the next 5 towards the last 3 years' level: the tissue
    # tolerance behind it is not kept for ever, and no study says how fast it goes [P]
    pall = faded_all(prof, p3, pall)
    if pall > p3 * 1.10:
        return max(5 * (pall // 5), 20), "the highest 8-week average you have held without breaking down afterwards, in all your history, faded if it was more than 3 years ago"
    return max(p3 * 1.10, 20), "110% of the highest 8-week average you have held without breaking down afterwards, in the last 3 years"


def goal_minutes(goal_time):
    """'2:50:00' or '39:30' as minutes, or None."""
    try:
        parts = [int(x) for x in str(goal_time).strip().split(":")]
    except ValueError:
        return None
    if len(parts) == 3:
        return parts[0] * 60 + parts[1] + parts[2] / 60
    return parts[0] + parts[1] / 60 if len(parts) == 2 else None


def goal_volume(goal_time, goal_miles):
    """The weekly miles a marathon goal time usually takes: 60 at 3:00, a mile more for each minute faster, within 40 and 90.

    A coaching rule of thumb [C]: no study sets a number. The one equation fitted to training (Tanda, 2011) puts a marathon just under
    three hours at about 60 to 70 miles a week, so 60 is the low end of that; it was 55 until 2.10.4. Across marathoners, more weekly distance goes with faster times (Doherty and
    colleagues, 2020; Fokkema and colleagues, 2020), and this file's own check on 6,582 marathons found about 5 to 7% faster per standard
    deviation of volume. Only for a marathon-length goal that has a goal time."""
    mins = goal_minutes(goal_time) if goal_time else None
    if mins is None or not 20 <= (goal_miles or 0) <= 30 or not 110 <= mins <= 330:
        return None
    return min(max(60 + (180 - mins), 40), 90)


def limits(prof, c, goal_miles, goal_time=None):
    """Personal planning limits from history. Rules of thumb; every value can be overridden in settings."""
    peak, peak_why = peak_from(prof)
    need = goal_volume(goal_time, goal_miles)
    held = prof.get("proven8_3y") or prof.get("best8_3y") or prof.get("recent8") or 0.0
    if need and need > peak:
        # the goal sets where the build is heading; what has been held before is kept in mind, not used as a ceiling: it is said, the
        # build still rises a step at a time, never more than a fifth above the best recent week, and holds when recovery slips
        over = f", which is more than the {held:.0f} you have held for eight weeks in the last 3 years, so watch how you recover" if held and need > held else ""
        peak, peak_why = need, (f"what a {goal_time} marathon usually takes ({need:.0f} miles a week){over}; the build rises a step at a time "
                                "and holds when recovery slips")
    peak = min(round(peak / 5) * 5, 90)
    if goal_miles is None or goal_miles < 10:
        long_spec, spec_weeks = min(max(0.30 * peak, 8), 16), 10
    elif goal_miles < 20:
        long_spec, spec_weeks = min(max(0.33 * peak, 10), 15), 12
    elif goal_miles <= 30:
        long_spec, spec_weeks = min(max(0.42 * peak, 16), 22), 18
    else:   # ultra: longer long runs, run easy
        long_spec, spec_weeks = min(max(0.45 * peak, 18), 28), 16
    young, long_base, long_floor = youth.limits(c), round(long_spec) - 3, max(round(0.45 * long_spec), 5)
    if young:
        if young["miles"] <= peak:
            peak, peak_why = young["miles"], f"the most this app plans at {young['age']}, whatever your history or goal"
        long_spec = min(long_spec, young["long"])
        long_base, long_floor = max(round(long_spec) - 1, 3), 3
    override = youth.apply(c).get("peak_miles_override")
    hr = c.get("hrmax") or prof.get("hrmax_observed") or 185
    return {
        "peak_why": "the peak week you set" if override else peak_why,
        "weeks_unbroken": prof.get("weeks_unbroken"),
        # learned from the athlete's own record (respond.py): shown, but only applied when switched on, as both rest on few data points
        "taper_shift": ((db.get("response") or {}).get("taper") or {}).get("shift", 0.0) if c.get("apply_learned") else 0.0,
        "emphasis": ((db.get("response") or {}).get("emphasis") or {}).get("kind") if c.get("apply_learned") else None,
        "past_miles": faded_all(prof, prof.get("proven8_3y") or 0.0, prof.get("proven8_all") or 0.0),
        "proven_miles": prof.get("proven8_year") or prof.get("proven8_3y") or prof.get("best8_3y") or prof["recent8"],
        "peak_miles": override or peak, "base_cap_miles": round(0.9 * (override or peak)),
        "long_run_cap_specific": round(long_spec), "long_run_cap_base": long_base, "long_run_floor": long_floor,
        "specific_weeks": spec_weeks, "hrmax": hr, "easy_hr_max": round(0.76 * hr), "steady_hr_max": round(0.82 * hr),
        "threshold_hr_cap": round(0.89 * hr), "marathon_hr_band": [round(0.825 * hr / 5) * 5, round(0.875 * hr / 5) * 5],
        "easy_hr_band": [round(0.72 * hr / 5) * 5, round(0.775 * hr / 5) * 5],
    }
