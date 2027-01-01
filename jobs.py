"""The pipeline (download, assess, plan, adjust, send) and the scheduler that keeps it running."""
import datetime as dt
import hashlib
import json
import re
import secrets
import threading
import time
import traceback

import assess
import backup
import calibrate
import db
import engine
import execution
import heat
import metwarn
import aerobic
import profile
import push
import rawsync
import results
import runnotes
import trends
import respond
import updates
import watch
import vault
from log import log, scrub

_lock = threading.Lock()
status = {"running": None, "progress": "", "error": None}


def races():
    out = db.rows("SELECT * FROM races ORDER BY date")
    for r in out:
        r["date"] = dt.date.fromisoformat(r["date"])
    return out


def context():
    c = db.cfg()
    c["threshold_correction"] = calibrate.value("threshold_correction")
    prof = db.get("profile") or profile.derive()
    rs = races()
    goal = engine.goal_race(rs, dt.date.today())
    return c, prof, rs, profile.limits(prof, c, goal["miles"] if goal else None, goal["goal_time"] if goal else None) if prof else None


def _store_week(monday, st, pl, final, c, today, keep=frozenset()):
    summary = {"mode": pl["mode"], "target": pl["target"], "total": pl["total"], "weeks_to_race": pl["weeks_to_race"], "why": pl["why"],
               "flags": st["flags"], "health": st["health"], "endurance": st["endurance"], "endurance_parts": st["endurance_parts"],
               "tp_why": st["tp_why"], "tp_raw": st["tp_raw"], "tp_prev": st["tp_prev"],
               "weeks": [dict(w, start=w["start"].isoformat()) for w in st["weeks"]]}
    db.run("INSERT INTO weeks(monday,mode,target,why,tp,final,summary) VALUES(?,?,?,?,?,?,?) ON CONFLICT(monday) DO UPDATE SET "
           "mode=excluded.mode,target=excluded.target,why=excluded.why,tp=excluded.tp,final=excluded.final,summary=excluded.summary",
           (monday.isoformat(), pl["mode"], pl["target"], json.dumps(pl["why"]), st["tp"], int(final), json.dumps(summary)))
    days = engine.apply_status([dict(d) for d in pl["days"]], db.rows("SELECT * FROM status"), (c.get("blocked_days") or []) + (c.get("maybe_days") or []))      # a maybe day is never filled with a run
    ran_today = sum(r["dist_m"] for r in db.rows("SELECT dist_m FROM activities WHERE sport='running' AND date=? AND dist_m>0", (today.isoformat(),))) >= 1609
    with db.connect() as con:
        for d in days:
            if d["date"] < today or (d["date"] == today and ran_today):
                continue      # a day already run keeps the session it was run against: rewriting it afterwards changes what the run is scored on
            if d["date"].isoformat() in keep:
                continue      # not rewritten this time (see kept_dates): a swap replayed onto it would be applied twice
            con.execute("INSERT INTO plan(date,type,label,miles,steps,strength,note,source,adjust) VALUES(?,?,?,?,?,?,?,'auto',NULL) "
                        "ON CONFLICT(date) DO UPDATE SET type=excluded.type,label=excluded.label,miles=excluded.miles,steps=excluded.steps,"
                        "strength=excluded.strength,note=excluded.note,source='auto',adjust=NULL WHERE plan.source IS NOT 'manual'",      # a day the athlete set by hand stays
                        (d["date"].isoformat(), d["type"], d["label"], d["miles"], json.dumps(d["steps"]) if d["steps"] else None, d["strength"], d["note"]))


def swap(a, b):
    """Swap the sessions of two dates."""
    ra, rb = db.rows("SELECT * FROM plan WHERE date=?", (a,)), db.rows("SELECT * FROM plan WHERE date=?", (b,))
    if not ra or not rb:
        return False
    cols = ("type", "label", "miles", "steps", "note")
    with db.connect() as con:
        for src, dst in ((ra[0], b), (rb[0], a)):
            con.execute("UPDATE plan SET type=?,label=?,miles=?,steps=?,note=?,source='moved',adjust=NULL WHERE date=?", tuple(src[k] for k in cols) + (dst,))
    return True


def kept_dates(today, mon, rewrite_current):
    """Days the replan leaves as they are: the current week once its review is done (unless forced), today once it has been run, and days
    set by hand; then any day a move pairs with one of those, so both sides of a swap are either rewritten or kept together. A swap is
    replayed only onto days written fresh: replayed onto a kept day it would be applied a second time, and every hourly refresh would flip
    the two days back and forth, sending both to the watch again each time."""
    keep = {r["date"] for r in db.rows("SELECT date FROM plan WHERE source='manual' AND date>=?", (today.isoformat(),))}
    if not rewrite_current:
        keep |= {(mon + dt.timedelta(days=i)).isoformat() for i in range(7)}
    if sum(r["dist_m"] for r in db.rows("SELECT dist_m FROM activities WHERE sport='running' AND date=? AND dist_m>0", (today.isoformat(),))) >= 1609:
        keep.add(today.isoformat())
    for m in db.rows("SELECT a,b FROM moves WHERE (a<?) != (b<?)", (today.isoformat(), today.isoformat())):
        keep.add(max(m["a"], m["b"]))      # one side is past (a make-up of a missed day): the other side holds the session, and stays
    moves = db.rows("SELECT a,b FROM moves WHERE a>=? AND b>=?", (today.isoformat(), today.isoformat()))
    grew = True
    while grew:
        grew = False
        for m in moves:
            if (m["a"] in keep) != (m["b"] in keep):
                keep |= {m["a"], m["b"]}
                grew = True
    return keep


def replay_moves(today, keep=frozenset()):
    """After a replan, put the athlete's own rearrangements back (those still in the future) onto the days written fresh. A move whose days
    were kept is already in place."""
    db.run("DELETE FROM moves WHERE a<? AND b<?", (today.isoformat(), today.isoformat()))
    for m in db.rows("SELECT * FROM moves ORDER BY id"):
        if m["a"] not in keep and m["b"] not in keep:
            swap(m["a"], m["b"])


def safe_url(url):
    """Is this an address the app may post to? http(s) only, and never this computer or a cloud metadata address.

    Stops the notification setting being used to make the app call its own or other local services (server-side request forgery).
    Home-network addresses are allowed, because people run their own notification servers there.
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password:
            return False
        for info in socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip          # ::ffff:127.0.0.1 is 127.0.0.1
            if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
                return False
        return True
    except (ValueError, OSError):
        return False


def notify(text):
    """Optional: POST a short plain-text message to an address the athlete chose (for example an ntfy topic)."""
    url = vault.get("notify_url")
    if not url:
        return
    if not safe_url(url):
        log.warning("Notification address refused: it must be http(s) and must not point at this computer")
        return
    try:
        import requests
        requests.post(url, data=text.encode(), headers={"Title": "Periodize My Run", "Content-Type": "text/plain; charset=utf-8"}, timeout=15, allow_redirects=False)
        log.info("Notification sent")
    except Exception as e:
        log.warning("Notification failed: %s", type(e).__name__)


def today_message():
    c, today = db.cfg(), dt.date.today()
    r = db.rows("SELECT * FROM plan WHERE date=?", (today.isoformat(),))
    if not r:
        return None
    r = r[0]
    wk = db.rows("SELECT tp FROM weeks WHERE monday=?", ((today - dt.timedelta(days=today.weekday())).isoformat(),))
    adj = json.loads(r["adjust"]) if r["adjust"] else {}
    day = engine.as_run(dict(r, steps=json.loads(r["steps"]) if r["steps"] else None), adj)
    text = engine.describe(day, wk[0]["tp"], c["units"], adj.get("slow", 0.0)) if wk and day["steps"] else ""
    rd = db.get("readiness") or {}
    out = f"Today: {day['label']}" + (f" {engine.dist(day['miles'], c['units'])}" if day["miles"] else "") + (f"\n{text}" if text else "")
    if adj.get("easy"):
        out += "\n" + adj["advice"] + " " + "; ".join(adj.get("reasons", []))
    elif adj.get("slow"):
        out += f"\nPaces eased {adj['slow']:.1%}: " + "; ".join(adj.get("reasons", []))
    elif rd.get("level") in ("green", "amber"):
        out += "\nRecovery: " + "; ".join(rd.get("reasons", []))
    return out


def week_message(today=None):
    """Monday's short review: last week against its plan, and what this week is and why. None when there is no plan to review."""
    c, today = db.cfg(), today or dt.date.today()
    mon = today - dt.timedelta(days=today.weekday())
    prev = mon - dt.timedelta(days=7)
    now = db.rows("SELECT mode,target,why FROM weeks WHERE monday=?", (mon.isoformat(),))
    if not now:
        return None
    was = db.rows("SELECT target FROM weeks WHERE monday=?", (prev.isoformat(),))
    planned = db.rows("SELECT SUM(miles) m, COUNT(CASE WHEN miles>0 THEN 1 END) n FROM plan WHERE date>=? AND date<?", (prev.isoformat(), mon.isoformat()))[0]
    done = db.rows("SELECT SUM(dist_m) m, COUNT(*) n FROM activities WHERE sport='running' AND date>=? AND date<?", (prev.isoformat(), mon.isoformat()))[0]
    lines = []
    if planned["m"]:
        got = (done["m"] or 0) / 1609.344
        lines.append(f"Last week: {engine.dist(round(got, 1), c['units'])} in {done['n']} run{'s' if done['n'] != 1 else ''} against {engine.dist(round(planned['m'], 1), c['units'])} planned "
                     f"({round(100 * got / planned['m'])}%).")
    why = json.loads(now[0]["why"]) if now[0]["why"] else []
    tgt = engine.dist(round(now[0]["target"], 1), c["units"]) if now[0]["target"] else None
    head = f"This week: {now[0]['mode']}" + (f", about {tgt}" if tgt else "")
    if was and was[0]["target"] and now[0]["target"]:
        d = now[0]["target"] - was[0]["target"]
        if abs(d) >= 0.5:
            head += f" ({'up' if d > 0 else 'down'} {engine.dist(round(abs(d), 1), c['units'])} on last week)"
    lines.append(head + ".")
    if why:
        text = " ".join(str(x) for x in why[:2])
        lines.append("Why: " + (text if len(text) <= 300 else text[:297].rsplit(" ", 1)[0] + "..."))
    return "\n".join(lines)


def log_forecasts(rs, st, c, mon, today):
    """Keep what was predicted, week by week, for every race still to come, so that when the race is run the prediction made at the time
    (not one rebuilt afterwards) is what is checked. One entry per race per week; the current week is overwritten, so it is the last
    prediction of the week."""
    try:
        book = db.get("forecast_book") or {}
        for r in rs:
            if r["date"] < today or r["priority"] not in ("A", "B", "C"):
                continue
            now_s, full_s = assess.projection({"tp": st["tp"], "endurance": st["endurance"]}, c, r["miles"])
            e = book.setdefault(f"{r['date'].isoformat()}|{round(r['miles'], 1)}", {})
            e[mon.isoformat()] = [round(now_s), round(full_s)]
            for k in sorted(e)[:-40]:
                del e[k]
        for k in [k for k in book if k.split("|")[0] < (today - dt.timedelta(days=400)).isoformat()]:
            del book[k]
        db.put("forecast_book", book)
    except Exception as e:        # noqa: BLE001 - a log entry must never stop planning
        log.warning("Forecast log not updated: %s", type(e).__name__)


def replan(force=False):
    """Plan the current week from actual data, and the following week provisionally."""
    c, prof, rs, L = context()
    if not prof:
        return
    today = dt.date.today()
    mon = today - dt.timedelta(days=today.weekday())
    prev = db.rows("SELECT tp FROM weeks WHERE monday<? AND final=1 ORDER BY monday DESC LIMIT 1", (mon.isoformat(),))
    st = assess.assess(c, L, mon, prev[0]["tp"] if prev else None)
    if st is None:   # no running in the last eight weeks: start from the athlete's recent race, or a cautious guess
        st = assess.assess(c, L, mon, c.get("seed_threshold") or assess.MI / 540)
    if st is None:
        log.warning("Not enough running data in the last eight weeks to plan from")
        return
    prevw = db.rows("SELECT summary FROM weeks WHERE monday=?", ((mon - dt.timedelta(days=7)).isoformat(),))
    st["statuses"] = db.rows("SELECT * FROM status")
    st["last_away"] = engine.away_days(mon - dt.timedelta(days=7), st["statuses"]) >= 4
    st["flags_prev"] = (json.loads(prevw[0]["summary"]) if prevw and prevw[0]["summary"] else {}).get("flags") if prevw else None
    pl = engine.plan(st, c, L, rs)
    log_forecasts(rs, st, c, mon, today)
    cur = db.rows("SELECT final FROM weeks WHERE monday=?", (mon.isoformat(),))
    rewrite = bool(force or not cur or not cur[0]["final"])
    keep = kept_dates(today, mon, rewrite)
    if rewrite:
        _store_week(mon, st, pl, True, c, today, keep)
        log.info("Week of %s planned from your data: %s week, %s, threshold %s/%s", mon, pl["mode"], engine.dist(pl["total"], c["units"]),
                 engine.pace(st["tp"], c["units"]), c["units"])
    # the following weeks are provisional: each assumes the one before goes to plan, and all are redone at every weekly review
    ahead = max(int(c["weeks_ahead"]), -(-int(c["push_days"]) // 7))   # always plan far enough ahead to fill the watch
    for k in range(1, ahead + 1):
        st = engine.project(st, pl)
        pl = engine.plan(st, c, L, rs)
        _store_week(mon + dt.timedelta(weeks=k), st, pl, False, c, today, keep)
        log.info("Week of %s planned provisionally: %s week, %s", mon + dt.timedelta(weeks=k), pl["mode"], engine.dist(pl["total"], c["units"]))
    season, n = [], 0                     # an outline of every week to the goal race, each assuming the one before goes to plan
    while pl.get("goal") and n < 60:
        st = engine.project(st, pl)
        pl = engine.plan(st, c, L, rs)
        n += 1
        season.append({"monday": st["monday"].isoformat(), "mode": pl["mode"], "total": pl["total"], "long": pl["long"]})
        if pl["mode"] == "race" and pl["goal"] and pl["goal"]["date"] < st["monday"] + dt.timedelta(days=7):
            break
    db.put("season", season)
    beyond = (mon + dt.timedelta(weeks=ahead + 1)).isoformat()
    db.run("DELETE FROM plan WHERE date>=? AND garmin_id IS NULL AND strength_id IS NULL", (beyond,))
    db.run("DELETE FROM weeks WHERE monday>=?", (beyond,))
    replay_moves(today, keep)


def reshuffle(today=None):
    """A session missed earlier this week is moved to the first later day that keeps a day of easy running or rest either side of every hard day.

    It replaces that day's easy run. If no day fits, the session is dropped: cramming it in costs more than it gains.
    Hard days are never placed back to back; that spacing is standard coaching practice, not a research threshold.
    """
    today = today or dt.date.today()
    mon = today - dt.timedelta(days=today.weekday())
    c, prof, rs, L = context()
    wk = db.rows("SELECT tp FROM weeks WHERE monday=?", (mon.isoformat(),))
    if not L or not wk:
        return []
    tp, hard = wk[0]["tp"], ("Key", "Long", "Race")
    plan = {dt.date.fromisoformat(r["date"]): r for r in db.rows("SELECT * FROM plan WHERE date>=? AND date<?", (mon.isoformat(), (mon + dt.timedelta(days=7)).isoformat()))}
    runs = {}
    for r in assess.load_runs(mon, today):
        runs.setdefault(r["date"], []).append(r)
    ran = lambda d: sum(r["mi"] for r in runs.get(d, [])) >= 1
    off = [(dt.date.fromisoformat(s["start"]), dt.date.fromisoformat(s["end"]) if s["end"] else dt.date.max) for s in db.rows("SELECT start,end FROM status")]
    moved = {k: v for k, v in (db.get("reshuffled") or {}).items() if k >= mon.isoformat()}
    out = []
    for i in range((today - mon).days):
        d = mon + dt.timedelta(days=i)
        p = plan.get(d)
        if not p or p["type"] != "Key" or engine.is_club(p) or not p["steps"] or ran(d) or any(a <= d <= b for a, b in off):
            continue
        k = d.isoformat()
        if k in moved and (moved[k] is None or (plan.get(dt.date.fromisoformat(moved[k])) or {}).get("source") == "reshuffled"):
            continue
        elsewhere = any((plan.get(e) or {}).get("type") not in hard and (execution.score(p, rr, tp, L) or {}).get("score", 0) >= 65 for e, rr in runs.items() if e != d)
        if elsewhere:
            moved[k] = None           # the session was run on another day; nothing to move
            continue

        def is_hard(e):
            q = plan.get(e)
            return bool(q) and q["type"] in hard and (e >= today or ran(e))

        target = None
        for jx in range((today - mon).days, 7):
            e = mon + dt.timedelta(days=jx)
            q = plan.get(e)
            if q and q["type"] == "Easy" and q["source"] not in ("moved", "manual") and e.weekday() not in (c.get("blocked_days") or []) and e.weekday() not in (c.get("maybe_days") or []) \
                    and not is_hard(e - dt.timedelta(days=1)) and not is_hard(e + dt.timedelta(days=1)) and not any(a <= e <= b for a, b in off):
                target = e
                break
        moved[k] = target.isoformat() if target else None
        if target:
            db.run("UPDATE plan SET type=?,label=?,miles=?,steps=?,note=?,source='reshuffled',adjust=NULL WHERE date=?",
                   (p["type"], p["label"], p["miles"], p["steps"], f"Moved from {d:%A}, which was missed.", target.isoformat()))
            plan[target] = dict(plan[target], type=p["type"], source="reshuffled")
            log.info("Missed session on %s (%s) moved to %s", d, p["label"], target)
            out.append((k, target.isoformat()))
        else:
            log.info("Missed session on %s (%s) dropped: no later day this week keeps hard days apart", d, p["label"])
    db.put("reshuffled", moved)
    return out


def _weather_safety(adj, plan, today, level, c):
    """An Orange or Red Met Éireann warning for the run hour, or a forecast of thunder, ice, heavy snow or damaging wind, turns the run into
    an easy one (Red: no outdoor run). The warning itself is shown unchanged elsewhere; this is only the app's advice about it."""
    if not c.get("heat_adjust") or plan["type"] in ("Race", "Rest"):
        return adj
    hr = heat.run_hour(today)
    warn, f = metwarn.hold(today, hr), heat.at(today, hr)
    why = (f or {}).get("severe")
    if not warn and not why:
        return adj
    if warn:
        red = warn["severity"] == "Extreme"
        reason = f"Met Éireann has an {warn['event']} warning (issued {warn['sent'][:16].replace('T', ' ')}) that covers your run time"
        advice = ("Do not run outdoors today: rest, or use a treadmill." if red else
                  "Changed to an easy run today: keep off exposed routes, or use a treadmill, and cut it short if it turns bad.") + " The session comes back once the warning has ended."
    else:
        reason = f"{why} is forecast at {hr}:00"
        advice = "Changed to an easy run today: it is not safe for hard running outdoors. Use a treadmill, or run at another hour if there is a safer one."
    if adj and adj.get("easy"):
        adj["reasons"] = adj["reasons"] + [reason]
        adj["advice"] = adj.get("advice", "") + " " + advice
        adj["weather"] = True
        return adj
    return {"slow": 0.0, "level": level, "reasons": [reason], "easy": True, "weather": True, "advice": advice}


RUN_DONE = 0.6        # this share of the planned miles run means today's session is behind you [C]


def adjust():
    """Today's readiness, and today's pace adjustment."""
    c = db.cfg()
    today = dt.date.today()
    r = engine.readiness(today, c)
    r["date"] = today.isoformat()
    db.put("readiness", r)
    hist = {k: v for k, v in (db.get("readiness_log") or {}).items() if k >= (today - dt.timedelta(days=14)).isoformat()}
    if r["level"] != "unknown":
        hist[today.isoformat()] = r["points"]
    db.put("readiness_log", hist)
    db.run("UPDATE plan SET adjust=NULL WHERE date>?", (today.isoformat(),))
    row = db.rows("SELECT * FROM plan WHERE date=?", (today.isoformat(),))
    if c.get("heat_adjust"):
        try:
            metwarn.refresh()
        except Exception:
            log.error("Met Éireann warnings failed\n%s", traceback.format_exc())
    if row and (c["daily_adjust"] or c.get("heat_adjust")):
        steps = json.loads(row[0]["steps"]) if row[0]["steps"] else []
        club = engine.is_club(row[0])
        fast = club or row[0]["type"] != "Race" and any((s[0] == "d" and s[2] in engine.QUALITY) or s[0] == "r" for s in steps)
        # the "Daily adjustment" slider: 100 is the full rules, lower values ease paces less and need more warning signs before a
        # session becomes an easy run, and 0 leaves the session alone
        dyn = c["readiness_response"] if c["daily_adjust"] else 0       # with only the weather switched on, recovery changes nothing
        slow = r["slow"] * dyn / 100
        adj = {"slow": slow, "reasons": r["reasons"], "level": r["level"]} if fast and dyn > 0 and slow > 0 else None
        # a bad morning, or a warning sign three mornings running, turns the session into an easy run: when signs persist, the
        # trials of readiness-guided training swapped hard days for easy ones rather than only slowing them
        run3 = all(hist.get((today - dt.timedelta(days=i)).isoformat(), 0) >= 1 for i in range(3))
        enough = r["points"] >= 3 + round((100 - dyn) / 25)
        if adj and (enough or (run3 and dyn >= 75)):
            adj.update({"easy": True, "slow": 0.0, "advice": "Changed to an easy run today because " +
                        ("several warning signs agree." if enough else "a warning sign has lasted three mornings.") +
                        " The session comes back once you have recovered."})
            if club:
                adj["advice"] = "Club today: run it easy, or give it a miss. " + ("Several warning signs agree." if enough else "A warning sign has lasted three mornings.")
        elif adj and club and not steps:
            adj = None          # planned before club days carried a session: there is nothing here to ease
        # inside the weeks after an illness, any warning sign eases the long run and turns a session into easy running: a relapse
        # costs far more than a gentle few days (see PRINCIPLES.md, illness)
        # the slider also sets how many points it takes: 1 at 100%, up to 4 at 25%, and none at 0%
        ill = engine.illness_signs(r, today, db.rows("SELECT * FROM status"))
        if dyn < 100 and r["points"] < 1 + round((100 - dyn) / 25):
            ill = []
        # pain reported on two days in a week holds the sessions at easy running for a few days, whatever the slider's thresholds
        ps = engine.pain_state(today, db.get("pain") or {})
        if ps["active"] and dyn > 0:
            ill = ill + ps["reasons"]
        if ill and dyn > 0 and row[0]["type"] in ("Long", "Key") and not (adj and adj.get("easy")):
            planned = row[0]["miles"] or 0
            cap = max(engine.half(min(planned * 0.6, 8)), 3) if row[0]["type"] == "Long" else None
            adj = {"slow": 0.0, "level": r["level"], "reasons": ill, "easy": True, "recovery": True,
                   "advice": (f"Eased to an easy {engine.dist(cap, c['units'])} today" if cap else "Changed to an easy run today") +
                             (" because you have reported pain on more than one day this week. Easy running is fine while it is mild and settles by the "
                              "next morning. The session comes back three days after the last report." if ps["active"] else
                              " because you are recovering from an illness and your recovery signs are not back to normal yet. "
                              "The session comes back once they are.")}
            if cap:
                adj["miles"] = cap
            if club:
                adj["advice"] = "Club today: run it easy, or give it a miss, " + ("because you have reported pain on more than one day this week." if ps["active"] else "because you are still recovering from an illness.")
        h = heat.for_today(today) if c.get("heat_adjust") and fast and steps else None
        if h and not (adj and adj.get("easy")):
            say = f"the forecast at {h['hour']}:00 is {h['temp']}°C with a dew point of {h['dew']}°C"
            if h["pct"] is None:
                adj = {"slow": 0.0, "level": r["level"], "reasons": [say], "easy": True, "heat": h,
                       "advice": "Changed to an easy run today: it will be too hot and humid for hard running. Run early or late if you can."}
            elif h["pct"] > 0:
                adj = adj or {"slow": 0.0, "reasons": [], "level": r["level"]}
                adj["slow"] = round(adj["slow"] + h["pct"] / 100, 4)
                adj["reasons"] = adj["reasons"] + [f"{say}: paces eased {h['pct']:g}% for the heat"]
                adj["heat"] = h
        # wind slows fast running, whatever the temperature: a modelled allowance for a loop route at the same effort (see heat.wind_pct)
        if h and not (adj and adj.get("easy")) and h.get("wind_pct"):
            adj = adj or {"slow": 0.0, "reasons": [], "level": r["level"]}
            adj["slow"] = round(adj["slow"] + h["wind_pct"] / 100, 4)
            adj["reasons"] = adj["reasons"] + [f"the forecast wind at {h['hour']}:00 is {heat.mph_or_kmh(h['wind'], c['units'])}"
                                               f"{'' if not h.get('gust') else ', gusting to ' + heat.mph_or_kmh(h['gust'], c['units'])}: "
                                               f"paces eased {h['wind_pct']:g}% for the wind on a loop route"]
            adj["wind"] = h["wind_pct"]
        adj = _weather_safety(adj, row[0], today, r["level"], c)
        ran = db.rows("SELECT SUM(dist_m) AS m FROM activities WHERE sport='running' AND date=?", (today.isoformat(),))[0]["m"] or 0
        if not (row[0]["miles"] and ran >= RUN_DONE * row[0]["miles"] * assess.MI):      # once it is run, the day keeps the paces it was run to
            db.run("UPDATE plan SET adjust=? WHERE date=?", (json.dumps(adj) if adj else None, today.isoformat()))
    if r["level"] == "unknown" and not watch.has_recovery_data():
        r["reasons"] = [f"{watch.NAMES[watch.name()]} gives no sleep or heart-rate variability, so sessions are not adjusted day by day."]
        db.put("readiness", r)
    log.info("Readiness today: %s (%s)", r["level"], "; ".join(r["reasons"]))
    return r


# The first build in five steps, each known by how its progress messages begin, with the usual seconds for a whole step. The usual time is
# only used for steps still to come; the step under way is timed from its own pace.
SETUP_STEPS = ((("Reading your activity", "Activity history", "FIT files", "COROS"), 60),
               (("VO2max", "Weather", "Downloading recent runs", "Run detail"), 400),
               (("Downloading sleep", "Health data"), 1450),
               (("Learning", "Planning"), 30),
               (("Sending",), 200))
_pace = {"name": None, "t0": 0.0}


def _begin(kind):
    _pace.update({"name": None, "t0": 0.0})
    status.update({"running": kind, "progress": "Starting", "error": None, "step": None, "done": None, "total": None, "left_s": None,
                   "at": db.utc_iso(dt.datetime.now())})


def _progress(m):
    """Say what the job is doing. For the first build, which takes long enough to look stuck, also which step it is on, how far
    through it is, about how long is left, and when it last moved."""
    now = {"progress": m, "at": db.utc_iso(dt.datetime.now()), "done": None, "total": None, "left_s": None}
    if status["running"] == "setup":
        step = next((i for i, (starts, _) in enumerate(SETUP_STEPS, 1) if m.startswith(starts)), None) or status.get("step") or 1
        now["step"] = step
        name, t = m.split(":")[0], time.monotonic()
        if name != _pace["name"]:
            _pace.update({"name": name, "t0": t})
        found = re.search(r"(\d+) of (\d+)", m)
        later = sum(s for _, s in SETUP_STEPS[step:])
        if found:
            i, n = int(found[1]), int(found[2])
            now["done"], now["total"] = i, n
            # the clock starts at the first message, which comes once item 1 is done (or, when sending, as it begins): i - 1 items since then
            each = (t - _pace["t0"]) / (i - 1) if i > 3 else SETUP_STEPS[step - 1][1] / max(n, 1)
            now["left_s"] = round(each * (n - i) + later)
        elif step > 1:
            now["left_s"] = SETUP_STEPS[step - 1][1] + later
    status.update(now)


QUEUED = ("replan", "readiness", "push")      # jobs that only bring things up to date, so asking again while one runs means "once more when it ends"
_qlock = threading.Lock()
_again = set()


def _owe(kind):
    """Write down that a replan, readiness or push is owed, so a restart before it finishes (a deploy, a power cut) does not lose it."""
    if kind in QUEUED:
        owed = db.get("pending_jobs") or []
        if kind not in owed:
            db.put("pending_jobs", owed + [kind])


def _settled(kind):
    """The job ran to the end; forget it unless another request for it came in while it ran."""
    if kind in QUEUED and kind not in _again:
        db.put("pending_jobs", [k for k in db.get("pending_jobs") or [] if k != kind])


INTERRUPTED = "Interrupted by a restart"
SETUP_TRIES = 3      # a first build cut short this many times in a row is not started again by itself: something is stopping it


def _resume_setup():
    """Carry on a first build that a restart cut short. Runs already downloaded are kept, so it picks up where it stopped. A build
    that ended with an error is left for the athlete to start again from the page."""
    last = db.rows("SELECT finished,message FROM jobs WHERE kind='setup' ORDER BY id DESC LIMIT ?", (SETUP_TRIES,))
    if not last or last[0]["finished"]:
        return
    db.run("UPDATE jobs SET finished=?, ok=0, message=? WHERE kind='setup' AND finished IS NULL", (dt.datetime.now().isoformat(timespec="seconds"), INTERRUPTED))
    if len(last) == SETUP_TRIES and all(not r["finished"] or r["message"] == INTERRUPTED for r in last):
        log.error("The first build was cut short %d times in a row; not starting it again by itself", SETUP_TRIES)
        return
    log.info("Resuming the first build, which was interrupted by a restart")
    start("setup")


def resume_pending():
    """At start-up, run what was owed when the app last stopped."""
    if not db.get("setup_done"):
        _resume_setup()
    else:
        for kind in db.get("pending_jobs") or []:
            if kind in QUEUED:
                log.info("Resuming %s, which was interrupted by a restart", kind)
                start(kind)


def run(kind):
    """Run one job now (blocking). kind: setup | daily | replan | readiness | push.

    A change made while a job is running (a setting, a race, a holiday) is not lost: its replan, readiness or push is queued and runs
    straight after, with nothing in between that looks idle. Only the heavy kinds, setup and daily, are refused while another job runs."""
    _owe(kind)
    with _qlock:
        if not _lock.acquire(blocking=False):
            if kind in QUEUED:
                _again.add(kind)
            return False
        _begin(kind)
    ok = False
    while kind:
        try:
            ok = _job(kind)
        except Exception:          # a job that dies before it can report must still let go of the lock
            log.error("=== %s crashed ===\n%s", kind, traceback.format_exc())
            ok = False
            status.update({"error": f"{kind} failed unexpectedly"})
        with _qlock:
            kind = _again.pop() if _again else None
            if kind:
                _begin(kind)
            else:
                status.update({"running": None, "progress": ""})
                _lock.release()
    return ok


def _job(kind):
    jid = db.run("INSERT INTO jobs(kind,started) VALUES(?,?)", (kind, dt.datetime.now().isoformat(timespec="seconds")))
    log.info("=== %s started ===", kind)
    ok, msg = True, ""
    try:
        c = db.cfg()
        if kind in ("setup", "daily"):
            _progress("Reading your activity history")
            watch.sync(kind, _progress)
            prof_ = profile.derive()
            found = results.detect()
            if found:
                log.info("Race results found in your history: %d new", found)
            if prof_:        # after the results, because the taper is learned from them
                respond.derive(db.get("hrmax") or prof_.get("hrmax_observed"))
        if kind in ("setup", "daily", "readiness"):
            heat.track(_progress)          # the weather each run was run in; does nothing unless weather is switched on
            watch.sync_rest(kind, c, _progress)
        if kind in ("setup", "daily", "replan"):
            if aerobic.read_tests():
                log.info("Aerobic test read from your watch")
            _c, _p, _r, _L = context()
            if _L:
                up = aerobic.maybe_raise_lthr(_L)
                if up:
                    log.info("Aerobic-run heart rate moved up to %d: you ran 10 miles at the previous level", up)
            _progress("Learning from your data")
            m = calibrate.run()
            if m:
                log.info("Model: " + "; ".join(f"{k} {v['value']:.3f} ({'learned from ' + str(v['n']) if v['learned'] else 'default'})" for k, v in m.items() if isinstance(v, dict)))
            _progress("Planning")
            replan(force=(kind in ("setup", "replan")))
        reshuffle()
        adjust()
        if c["push_enabled"] and watch.can_push():
            _progress("Sending workouts to Garmin")
            sent, removed, same = push.sync_calendar(db.cfg(), progress=_progress)
            msg = f"{sent} workouts sent, {same} unchanged"
        if kind == "daily" and watch.can_push():
            runnotes.sync(db.cfg())
        if kind in ("setup", "daily", "replan"):
            try:                       # keep the weekly fitness history for the trend charts up to date, so the page never waits for it
                _c, _p, _r, _L = context()
                if _L:
                    trends.history(_c, _L, dt.date.today())
            except Exception as e:
                log.error("Trend history update failed: %s", type(e).__name__)
        if kind == "daily" and c["auto_backup"]:
            backup.nightly()
        if kind == "setup":
            db.put("setup_done", True)
        if kind == "daily" or (kind == "readiness" and (db.get("readiness") or {}).get("level") != "unknown"):
            m = today_message()
            if m and db.get("notified") != dt.date.today().isoformat() and (db.get("readiness") or {}).get("level") != "unknown":
                notify(m)
                db.put("notified", dt.date.today().isoformat())
            if kind == "daily" and dt.date.today().weekday() == 0 and db.get("notified_week") != dt.date.today().isoformat():
                wm = week_message()      # Monday: last week against its plan, and what this week is and why
                if wm:
                    notify(wm)
                    db.put("notified_week", dt.date.today().isoformat())
    except watch.GaveUp as e:
        ok, msg = False, f"Garmin kept refusing requests ({e}). Progress is saved; it will resume on the next run."
        log.error("=== %s stopped: %s ===", kind, msg)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {scrub(str(e))[:200]}"
        log.error("=== %s failed ===\n%s", kind, traceback.format_exc())
    watch.save()
    db.run("UPDATE jobs SET finished=?, ok=?, message=? WHERE id=?", (dt.datetime.now().isoformat(timespec="seconds"), int(ok), msg, jid))
    if ok:
        _settled(kind)
        log.info("=== %s finished: %s ===", kind, msg or "done")
    status.update({"error": None if ok else msg})
    return ok


def start(kind):
    _owe(kind)
    with _qlock:
        if status["running"]:
            if kind in QUEUED:
                _again.add(kind)       # see run: not lost, it runs once the current job ends
            return False
    t = threading.Thread(target=run, args=(kind,), daemon=True)
    t.start()
    for _ in range(300):        # return once the job has marked itself as running (or has already finished), so a caller that looks at once never sees "idle" before it begins
        if status["running"] or not t.is_alive():
            break
        time.sleep(0.01)
    return True


def last_ok(kinds=("setup", "daily")):
    q = ",".join("?" * len(kinds))
    r = db.rows(f"SELECT finished FROM jobs WHERE ok=1 AND kind IN ({q}) ORDER BY id DESC LIMIT 1", kinds)  # nosec B608
    return dt.datetime.fromisoformat(r[0]["finished"]) if r else None


CHECK_HOURS_UTC = tuple(range(24))      # a sync slot every hour
JITTER_S = 1800      # every scheduled contact with Garmin moves up to 30 minutes either way


def jitter(tag):
    """A fixed random offset, from -30 to +30 minutes, for one scheduled run.

    Each install has its own random seed, so installs do not all reach Garmin at the same moment, and each run (a date and a slot)
    gets its own offset, so one install does not always call at the same minute either. The offset for a run never changes, so the
    scheduler, which wakes every five minutes, agrees with itself about when the run is due.
    """
    seed = db.get("jitter_seed")
    if not seed:
        seed = secrets.token_hex(16)
        db.put("jitter_seed", seed)
    h = hashlib.sha256(f"{seed}:{tag}".encode()).digest()
    return dt.timedelta(seconds=int.from_bytes(h[:4], "big") % (2 * JITTER_S + 1) - JITTER_S)


def check_offset(tag):
    """A fixed random offset, from 0 to 59 minutes past the hour, for one hourly sync slot (same seed and rules as `jitter`)."""
    return dt.timedelta(seconds=int((jitter(tag) + dt.timedelta(seconds=JITTER_S)).total_seconds()) * 3599 // (2 * JITTER_S))


def _local(t):
    return t.astimezone().replace(tzinfo=None)


def _check_due(now):
    """True when a sync slot (every hour, each at its own random time past the hour) has passed since the last successful sync."""
    utc = now.astimezone(dt.UTC)
    slots = [(utc.replace(hour=h, minute=0, second=0, microsecond=0) + dt.timedelta(days=d)) for d in (-1, 0, 1) for h in CHECK_HOURS_UTC]
    due = [t + check_offset("check " + t.isoformat()) for t in slots]
    passed = [t for t in due if t <= utc]
    if not passed:
        return False
    lo = last_ok()      # a sync (setup or daily); a replan or a calendar push reads no new runs, so it does not count
    return lo is None or lo < _local(max(passed))


def _update_due(now):
    """Once a day, at a random time for this install: has a day passed since the last check?"""
    last = (db.get("update_info") or {}).get("checked")
    due = now.replace(hour=12, minute=0, second=0, microsecond=0) + jitter("update " + now.date().isoformat()) * 24   # anywhere in the day
    return now >= due and (not last or last[:10] < now.date().isoformat())


def daily_due(now):
    """When today's daily sync is due: the chosen time, moved by today's jitter."""
    hh, mm = (int(x) for x in db.get("run_time").split(":"))
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0) + jitter("daily " + now.date().isoformat())


_history = {"thread": None}


def _history_due(now):
    """Is there Garmin history to fill, and is nothing else using Garmin? It never runs during a sync or while Garmin has limited it."""
    if not (db.get("setup_done") and watch.name() == "garmin" and watch.connected()) or status["running"]:
        return False
    t = _history["thread"]
    return not (t and t.is_alive()) and not rawsync.paused(now) and rawsync.has_gaps(now.date())


def _history_start():
    """Fill the gaps in the daily Garmin records in a thread of its own, so the sync job and its lock are never held by it. It stops
    between requests the moment a sync starts, and the scheduler starts it again once the sync is over."""
    def work():
        try:
            rawsync.run(stop=lambda: bool(status["running"]))
        except Exception:
            log.error("Saving the daily Garmin records failed\n%s", traceback.format_exc())
    _history["thread"] = threading.Thread(target=work, name="garmin-history", daemon=True)
    _history["thread"].start()


def scheduler():
    """Runs for the life of the app. Once a day at the chosen time it downloads, reviews and sends; it catches up after downtime,
    and re-checks the morning's sleep and HRV until the watch has synced. Every hour, at a random time past the hour, it syncs again,
    so new runs are read, the plan follows them, and the Garmin calendar is kept holding the planned workouts for the next `push_days`
    days."""
    last_try = None
    while True:
        try:
            if db.get("setup_done") and db.get("auto_backup") and dt.datetime.now().hour >= 2:
                backup.nightly()          # once a day, whether or not Garmin could be reached
            if db.get("setup_done") and watch.connected() and not status["running"]:
                now = dt.datetime.now()
                due = daily_due(now)
                lo = last_ok()
                recently_tried = last_try and (now - last_try).total_seconds() < 1800
                if not recently_tried and ((now >= due and (lo is None or lo < due)) or (lo is None or (now - lo).total_seconds() > 26 * 3600)):
                    last_try = now
                    run("daily")
                elif not recently_tried and (db.get("readiness") or {}).get("level") == "unknown" and now.hour < 13 and \
                        (db.get("readiness") or {}).get("date") == now.date().isoformat():
                    last_try = now
                    run("readiness")
                elif not recently_tried and _check_due(now):
                    last_try = now
                    run("daily")      # the full sync, not only the calendar check: runs done later in the day arrive within hours
            if _history_due(dt.datetime.now()):
                _history_start()
            if db.get("setup_done") and db.get("update_check") and _update_due(dt.datetime.now()):
                updates.check()
        except Exception:
            log.error("scheduler error\n%s", traceback.format_exc())
        time.sleep(300)
