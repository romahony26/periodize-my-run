"""Does the walking outside your runs go with better fitness? Measured on the athlete's own history, not assumed.

Walking more is tied to better health and, in people who were inactive, to a fitter heart: a higher aerobic capacity and a lower resting
heart rate (Murtagh and colleagues 2015; Hanson and Jones 2015), and to lower mortality up to about 8,000-10,000 steps a day (Paluch and
colleagues 2022). For someone who already runs most days the extra stimulus is small, because walking is far easier than easy running,
so whether it shows in this athlete's markers is a question for their data. [R]

The history is cut into 4-week blocks. For each block, three markers of aerobic fitness: resting heart rate, easy pace at a fixed heart
rate (heat- and hill-adjusted where the app can), and the watch's VO2max estimate. Each is set against the steps walked outside runs in
the 4 weeks before the block, holding constant what else moves them: running miles (that block and the one before), the time of year
(summer brings both more walking and heat), slow change over the years (age), and which watch was worn (watches count steps and read heart
rate differently). Blocks next to each other are alike, so the uncertainty is widened for that. A link is called only when the whole of
its likely range is on one side of zero; this shows association in one person's history, not cause. [P]
"""
import datetime as dt
import math
import statistics

import assess
import db

BLOCK_DAYS = 28
PER_STEPS = 2000          # effects are given for 2,000 more steps a day, about 20 minutes of walking
MIN_BLOCKS = 20           # fewer usable blocks than this and no verdict is given
YEARS = 10
_CACHE = {"key": None, "data": None}


def _ols(X, y):
    """Least squares by the normal equations. Returns (coefficients, inverse of X'X, residuals), or None if the columns are not independent."""
    k = len(X[0])
    a = [[sum(r[i] * r[j] for r in X) for j in range(k)] + [1.0 if i == j else 0.0 for j in range(k)] for i in range(k)]
    for c in range(k):
        p = max(range(c, k), key=lambda r: abs(a[r][c]))
        if abs(a[p][c]) < 1e-9:
            return None
        a[c], a[p] = a[p], a[c]
        piv = a[c][c]
        a[c] = [v / piv for v in a[c]]
        for r in range(k):
            if r != c and a[r][c]:
                f = a[r][c]
                a[r] = [v - f * w for v, w in zip(a[r], a[c], strict=True)]
    inv = [row[k:] for row in a]
    xty = [sum(r[i] * yy for r, yy in zip(X, y, strict=True)) for i in range(k)]
    beta = [sum(inv[i][j] * xty[j] for j in range(k)) for i in range(k)]
    res = [yy - sum(b * v for b, v in zip(beta, r, strict=True)) for r, yy in zip(X, y, strict=True)]
    return beta, inv, res


def _easy_speed(r, lo, hi):
    """Speed per heartbeat (metres a second for each beat a minute) of an easy run on the flat, from its totals, or None if the run
    cannot be compared: outside the easy heart rates, shorter than 20 minutes, trail or treadmill, or hilly with no trusted adjustment.
    Totals rather than second-by-second data, so every run in the history is measured the same way. Heat is allowed for when weather
    tracking is on (assess.load_runs)."""
    hr, t, d = r.get("avg_hr"), r.get("timer_s"), r.get("dist_m")
    if not (hr and t and d) or not lo - 5 <= hr < hi + 5 or t < 1200:
        return None
    if (r.get("sub_sport") or "") in ("treadmill", "indoor_running", "trail") or "trail" in (r.get("name") or "").lower():
        return None
    if r.get("gap_ok") and r.get("gap_ratio"):
        flat = min(max(r["gap_ratio"], 0.97), 1.20)
    elif (r.get("ascent_m") or 0) <= 8 * d / 1000:
        flat = 1.0                      # flat enough not to need it
    else:
        return None
    return d * flat * (r.get("wx_k") or 1.0) / t / hr


def blocks(today, years=YEARS):
    """4-week blocks, oldest first, each with walking, running and the three markers (None where too few days to say)."""
    end = today - dt.timedelta(days=today.weekday())
    n = years * 13
    start = end - dt.timedelta(days=BLOCK_DAYS * n)
    steps = assess.offrun_steps(start, end)
    rhr = {r["date"]: r["rhr"] for r in db.rows("SELECT date, rhr FROM daily WHERE rhr>0 AND date>=? AND date<?", (start.isoformat(), end.isoformat()))}
    c = db.cfg()
    hrmax = c.get("hrmax") or 0
    runs = assess.load_runs(start, end)
    vo2 = {r["id"]: r["vo2max"] for r in db.rows("SELECT id, vo2max FROM activities WHERE sport='running' AND vo2max>0 AND date>=? AND date<?",
                                                  (start.isoformat(), end.isoformat()))}
    lo, hi = (hrmax - 50, hrmax - 40) if hrmax else (0, 0)       # easy running: about 45 below maximum
    out = []
    for i in range(n):
        b0 = start + dt.timedelta(days=BLOCK_DAYS * i)
        days = [(b0 + dt.timedelta(days=j)).isoformat() for j in range(BLOCK_DAYS)]
        rs = [r for r in runs if b0 <= r["date"] < b0 + dt.timedelta(days=BLOCK_DAYS)]
        s = [steps[d] for d in days if d in steps]
        h = [rhr[d] for d in days if d in rhr]
        sec = met = 0.0
        for r in rs:
            e = _easy_speed(r, lo, hi)
            if e:
                sec, met = sec + r["timer_s"], met + e * r["timer_s"]
        v = [vo2[r["id"]] for r in rs if r["id"] in vo2]
        devs = [r.get("device") for r in rs if r.get("device")]
        out.append({"start": b0, "steps": statistics.mean(s) if len(s) >= 20 else None,
                    "miles": sum(r["mi"] for r in rs) / 4,
                    "rhr": statistics.mean(h) if len(h) >= 14 else None,
                    "pace": 1609.344 / (met / sec * (lo + hi) / 2) if sec >= 3600 and met else None,      # seconds a mile at the easy heart rate
                    "vo2": statistics.mean(v) if len(v) >= 3 else None,
                    "device": statistics.mode(devs) if devs else None})
    return out


MARKERS = (("rhr", "Resting heart rate", "bpm", False), ("pace", "Easy pace at the same heart rate", "s/mi", False),
           ("vo2", "VO2max (watch estimate)", "", True))


def link(bl, key):
    """The marker's change for PER_STEPS more steps a day in the 4 weeks before, other things held level."""
    rows = []
    for prev, cur in zip(bl, bl[1:], strict=False):
        if cur[key] is not None and prev["steps"] is not None:
            rows.append((cur, prev))
    if len(rows) < MIN_BLOCKS:
        return {"n": len(rows)}
    devs = sorted({cur["device"] for cur, _ in rows if cur["device"]})
    common = [d for d in devs if sum(1 for cur, _ in rows if cur["device"] == d) >= 3][1:]
    t0 = rows[0][0]["start"]
    X, y = [], []
    for cur, prev in rows:
        doy = 2 * math.pi * cur["start"].timetuple().tm_yday / 365.25
        X.append([1.0, prev["steps"] / PER_STEPS, cur["miles"] / 10, prev["miles"] / 10, math.sin(doy), math.cos(doy),
                  (cur["start"] - t0).days / 365.25] + [1.0 if cur["device"] == d else 0.0 for d in common])
        y.append(cur[key])
    fit = _ols(X, y)
    if not fit:
        return {"n": len(rows)}
    beta, inv, res = fit
    n, k = len(y), len(X[0])
    if n - k < 8:
        return {"n": n}
    s2 = sum(r * r for r in res) / (n - k)
    rho = sum(a * b for a, b in zip(res, res[1:], strict=False)) / sum(r * r for r in res) if any(res) else 0.0
    widen = math.sqrt((1 + rho) / (1 - rho)) if 0 < rho < 0.95 else 1.0     # neighbouring blocks are alike: fewer independent ones than it looks
    se = math.sqrt(max(s2 * inv[1][1], 0.0)) * widen
    return {"n": n, "effect": beta[1], "lo": beta[1] - 1.96 * se, "hi": beta[1] + 1.96 * se}


def summary(today):
    """The card: walking now against the athlete's normal, and for each marker whether more walking has gone with it being better."""
    n = db.rows("SELECT COUNT(*) n, MAX(date) m FROM daily")[0]
    key = (today.isoformat(), n["n"], n["m"])
    if _CACHE["key"] == key:
        return _CACHE["data"]
    bl = blocks(today)
    walked = [b["steps"] for b in bl if b["steps"] is not None]
    out = {"now": round(walked[-1]) if walked else None, "normal": round(statistics.median(walked)) if walked else None,
           "per": PER_STEPS, "blocks": sum(1 for b in bl if b["steps"] is not None),
           "years": round(sum(1 for b in bl if b["steps"] is not None) * BLOCK_DAYS / 365.25, 1), "markers": []}
    for k, name, unit, higher in MARKERS:
        r = link(bl, k)
        m = {"key": k, "name": name, "unit": unit, "n": r["n"]}
        if "effect" in r:
            better = (lambda v: v > 0) if higher else (lambda v: v < 0)
            m.update(effect=round(r["effect"], 2), lo=round(r["lo"], 2), hi=round(r["hi"], 2),
                     verdict="better" if better(r["lo"]) and better(r["hi"]) else "worse" if not better(r["lo"]) and not better(r["hi"]) and r["lo"] * r["hi"] > 0 else "unclear")
        else:
            m["verdict"] = "too little data"
        out["markers"].append(m)
    _CACHE.update(key=key, data=out)
    return out
