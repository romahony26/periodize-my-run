"""Periodize My Run web app. Start with:  python web.py   then open http://localhost:8321

Runs on a Mac or a Raspberry Pi. One athlete per install. The scheduler
thread keeps the plan and the watch up to date every day.
"""
import argparse
import datetime as dt
import gzip
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time

import requests

from flask import Flask, jsonify, request, send_file, send_from_directory, session

import assess
import backup
import calibrate
import db
import engine
import estimates
import execution
import recovery
import explain
import respond
import course
import functools
import mimetypes
import agegrade
import insights
import forecast
import garmin
import calfile
import heat
import coros
import walking
import watch
import youth
import aerobic
import jobs
import metwarn
import profile
import rawsync
import push
import results
import vault
import equiv
import trends
import updates
from flask.sessions import SecureCookieSessionInterface

from log import log, scrub, setup

HERE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=os.path.join(HERE, "static"))
mimetypes.add_type("application/manifest+json", ".webmanifest")
MIN_DIR = os.path.join(HERE, "static", "min")


def _shrunk():
    """Scripts with a shrunk copy in static/min made from the source as it is now (tools/minify.py). A copy whose source has changed
    since is never sent: the readable file goes instead, so the page always runs the code in static/."""
    try:
        with open(os.path.join(MIN_DIR, "manifest.json")) as f:
            man = json.load(f)
        out = set()
        for name, h in man.items():
            src = os.path.join(HERE, "static", name)
            if re.fullmatch(r"[a-z]+\.js", name) and os.path.isfile(src) and os.path.isfile(os.path.join(MIN_DIR, name)):
                with open(src, "rb") as s:
                    if hashlib.sha256(s.read()).hexdigest() == h:
                        out.add(name)
        return out
    except (OSError, ValueError, AttributeError):
        return set()


SHRUNK = _shrunk()


def _static(filename):
    if filename in SHRUNK:
        return send_from_directory(MIN_DIR, filename)
    return app.send_static_file(filename)


app.view_functions["static"] = _static
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024   # no request to this app needs to be larger


class Cookies(SecureCookieSessionInterface):
    """The login cookie is marked Secure whenever the browser reached the app over HTTPS, including through a proxy that terminates TLS."""

    def get_cookie_secure(self, app):
        return bool(app.config.get("SESSION_COOKIE_SECURE")) or request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


app.session_interface = Cookies()
app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True)
SETTINGS = ["units", "long_day", "run_days", "strength", "run_time", "push_enabled", "name_runs", "push_days", "easy_target", "daily_adjust", "readiness_response",
            "hrmax", "peak_miles_override", "weekly_increase", "volume_boost", "detail_weeks", "blocked_days", "maybe_days", "club_days", "notify_url", "weeks_ahead",
            "aero_test", "aero_test_weeks", "aero_runs", "aero_format", "forecast_completion", "week_start", "apply_learned", "easy_run_miles", "routine_weeks"]


def _is_num(v, lo, hi):
    return isinstance(v, int | float) and not isinstance(v, bool) and v == v and lo <= v <= hi


def _is_int(v, lo, hi):
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


# What each setting may hold. A value that fails its check is refused, so nothing malformed can be stored and break the planner later.
VALID = {
    "units": lambda v: v in ("mi", "km"), "long_day": lambda v: _is_int(v, 0, 6), "run_days": lambda v: _is_int(v, 3, 6), "week_start": lambda v: _is_int(v, 0, 6),
    "strength": lambda v: isinstance(v, bool), "push_enabled": lambda v: isinstance(v, bool), "name_runs": lambda v: isinstance(v, bool), "daily_adjust": lambda v: isinstance(v, bool), "readiness_response": lambda v: _is_int(v, 0, 100),
    "aero_test": lambda v: isinstance(v, bool), "aero_runs": lambda v: isinstance(v, bool), "apply_learned": lambda v: isinstance(v, bool),
    "run_time": lambda v: isinstance(v, str) and bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v)), "push_days": lambda v: v in (7, 14, 21) and not isinstance(v, bool),
    "easy_target": lambda v: v in ("none", "pace", "hr"), "aero_format": lambda v: v in ("short", "original"), "aero_test_weeks": lambda v: _is_int(v, 4, 8),
    "hrmax": lambda v: v is None or _is_num(v, 120, 230), "peak_miles_override": lambda v: v is None or _is_num(v, 10, 150),
    "weekly_increase": lambda v: _is_num(v, 0, 0.2), "volume_boost": lambda v: _is_num(v, 0, 0.15), "detail_weeks": lambda v: _is_int(v, 4, 104), "weeks_ahead": lambda v: _is_int(v, 1, 16),
    "forecast_completion": lambda v: v is None or _is_num(v, 0.5, 1),
    "easy_run_miles": lambda v: v is None or _is_num(v, 3, 12), "routine_weeks": lambda v: isinstance(v, bool),
    "blocked_days": lambda v: isinstance(v, list) and len(v) <= 6 and len(set(map(str, v))) == len(v) and all(_is_int(x, 0, 6) for x in v),
    "club_days": lambda v: isinstance(v, list) and len(v) <= 4 and len(set(map(str, v))) == len(v) and all(_is_int(x, 0, 6) for x in v),
    "maybe_days": lambda v: isinstance(v, list) and len(v) <= 6 and len(set(map(str, v))) == len(v) and all(_is_int(x, 0, 6) for x in v),
    "notify_url": lambda v: v is None or (isinstance(v, str) and len(v) <= 500),
}
PBKDF2_ROUNDS = 600_000        # OWASP's current figure for PBKDF2-HMAC-SHA256


def _hash(pw, salt, rounds=PBKDF2_ROUNDS):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), rounds).hex()


PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-Ip", "Via", "Tailscale-User-Login", "Cf-Connecting-Ip")


def _warnings(today):
    """Met Éireann's current warnings for the next three days, as issued, with the attribution the licence requires. None with the weather off."""
    if not db.get("heat_adjust"):
        return None
    out = None
    for i in range(3):
        day = today + dt.timedelta(days=i)
        f = metwarn.for_day(day)
        if f is None:
            return None
        out = out or ({k: f[k] for k in ("county", "fetched", "stale", "attribution")} | {"days": {}})
        if f["items"]:
            out["days"][day.isoformat()] = f["items"]
    return out


def _why(e, default="That could not be done."):
    """The message a ValueError was raised with, which this app wrote for the person to read."""
    msg = e.args[0] if e.args else None
    return msg if isinstance(msg, str) and msg else default


def _local():
    """Is the request from this computer itself? Only then is the app password not needed.

    A request relayed by a proxy on this computer (Tailscale Serve, nginx, Caddy) also arrives from 127.0.0.1, but it is someone
    else's. Proxies mark what they relay, so a marked request is never treated as local. For a proxy that adds no mark, start the
    app with --always-login.
    """
    if db.get("always_login") or any(h in request.headers for h in PROXY_HEADERS):
        return False
    return request.remote_addr in ("127.0.0.1", "::1")


def _allowed_hosts():
    names = {"localhost", socket.gethostname().lower(), socket.gethostname().lower() + ".local"}
    return names | {h.lower() for h in (db.get("allowed_hosts") or [])}


def _host_ok(host):
    host = host.rsplit(":", 1)[0].strip("[]").lower() if host.count(":") <= 1 else host.strip("[]").split("]")[0].lower()
    try:
        ipaddress.ip_address(host)      # a literal address cannot be a rebinding attack
        return True
    except ValueError:
        return host in _allowed_hosts()


def _no_password():
    """Was this copy started to run without an app password? Only whoever controls the service can choose that: it is read from the
    environment (PERIODIZE_NO_PASSWORD=1), never from the database, a request or a backup. Setting a password ends it."""
    return os.environ.get("PERIODIZE_NO_PASSWORD") == "1" and not db.get("app_password") and not db.get("always_login")


def _home_network():
    """Did the request come straight from a private address (the home network or its VPN)? A relayed one could be from anywhere."""
    if any(h in request.headers for h in PROXY_HEADERS):
        return False
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_private
    except ValueError:
        return False


SESSION_LIFETIME = dt.timedelta(days=90)
MAX_SESSIONS = 50


def _sid_key(sid):
    return hashlib.sha256(str(sid).encode()).hexdigest()


def _session_valid(sid):
    """A login is good only while the server still lists it: logging out, or a new app password, ends it everywhere for good."""
    return bool(sid) and (db.get("sessions") or {}).get(_sid_key(sid), 0) > time.time()


def _session_start():
    now = time.time()
    live = {k: v for k, v in (db.get("sessions") or {}).items() if v > now}
    live = dict(sorted(live.items(), key=lambda kv: kv[1])[-(MAX_SESSIONS - 1):])     # the oldest logins drop off first
    sid = secrets.token_urlsafe(24)
    live[_sid_key(sid)] = now + SESSION_LIFETIME.total_seconds()
    db.put("sessions", live)
    return sid


def _session_end(sid):
    live = db.get("sessions") or {}
    if live.pop(_sid_key(sid), None) is not None:
        db.put("sessions", live)


FAILS = {}            # address -> [failed attempts, locked until]
MAX_FAILS, LOCK_S = 5, 900


@app.before_request
def guard():
    if not _host_ok(request.host):          # every path, pages included: an unknown host name is a rebinding attempt
        return jsonify(error="This address is not allowed. Add it with: python web.py --allow-host NAME"), 400
    if not request.path.startswith("/api/"):
        return None
    if request.method in ("POST", "PUT", "PATCH"):
        try:
            body = request.get_json(silent=True)
        except RecursionError:
            body = None
        if not isinstance(body, dict):
            return jsonify(error="The request must be a JSON object."), 400
    origin = request.headers.get("Origin")
    if origin and origin.split("://", 1)[-1] != request.host:
        return jsonify(error="cross-site request refused"), 403
    if request.method != "GET" and request.headers.get("X-Requested-With") != "periodize":
        return jsonify(error="bad request"), 400       # every write, local or not, must come from the app's own page
    if request.path == "/api/auth" or _local():
        return None
    if _no_password() and _home_network():
        return None
    if not db.get("app_password"):
        return jsonify(auth="no_password"), 401
    if not session.get("ok") or not _session_valid(session.get("id")):
        return jsonify(auth="login"), 401
    return None


GZIP_TYPES = {"application/json", "text/html", "text/javascript", "application/javascript", "text/css", "text/plain", "image/svg+xml"}
GZIP_MIN = 1024


@app.after_request
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if request.is_secure:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    tiles = " https://tile.openstreetmap.org" if db.get("map_tiles") else ""     # map tiles only if the athlete switched real maps on
    resp.headers["Content-Security-Policy"] = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:" + tiles + "; connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    # text compresses to about a fifth: the page's scripts and its state are the bulk of what a phone downloads
    if (resp.status_code == 200 and resp.mimetype in GZIP_TYPES and "gzip" in request.headers.get("Accept-Encoding", "")
            and not resp.headers.get("Content-Encoding")):
        resp.direct_passthrough = False
        data = resp.get_data()
        if len(data) >= GZIP_MIN:
            resp.set_data(gzip.compress(data, 5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
    return resp


@app.post("/api/auth")
def auth():
    ip, now = request.remote_addr, time.time()
    n, until = FAILS.get(ip, (0, 0))
    if now < until:
        return jsonify(error=f"Too many attempts. Try again in {int((until - now) // 60) + 1} minutes."), 429
    stored = db.get("app_password")
    if not stored:
        return jsonify(error="No app password is set. On the device, run: python web.py --set-password"), 400
    pw = (request.json or {}).get("password")
    pw = pw if isinstance(pw, str) else ""
    if len(pw) > 256:           # hashing a huge string is wasted work an attacker can ask for repeatedly
        pw = ""
    if len(FAILS) > 5000:
        FAILS.clear()           # bounded memory; the lock on any one address is at most 15 minutes anyway
    rounds = stored.get("rounds", 200_000)
    if not hmac.compare_digest(_hash(pw, stored["salt"], rounds), stored["hash"]):
        n += 1
        FAILS[ip] = (0, now + LOCK_S) if n >= MAX_FAILS else (n, 0)
        log.warning("Failed app login from %s (%d)", ip, n)
        return jsonify(error="Wrong password."), 403
    FAILS.pop(ip, None)
    if rounds < PBKDF2_ROUNDS:      # stored with an older, weaker setting: re-hash now that the password is known to be right
        salt = secrets.token_hex(16)
        db.put("app_password", {"salt": salt, "hash": _hash(pw, salt), "rounds": PBKDF2_ROUNDS})
    session.clear()            # a fresh session on login, so a cookie planted beforehand is worthless
    session["ok"] = True
    session["id"] = _session_start()
    session.permanent = True
    log.info("App login from %s", ip)
    return jsonify(ok=True)


@app.delete("/api/auth")
def logout():
    _session_end(session.get("id"))
    session.clear()
    log.info("App logout from %s", request.remote_addr)
    return jsonify(ok=True)


UNINSTALL_WATCHER = "/etc/systemd/system/periodize-my-run-uninstall.path"


def cookie_name(port):
    """Browsers share cookies between ports of one address, so a second copy on another port needs its own name or each login would end the other."""
    return "session" if port == 8321 else f"session_{port}"


def _uninstall_ready():
    """Can Settings remove the app here? Only if the installer registered the watcher that acts on the request file."""
    if sys.platform == "darwin":
        return os.path.isfile(os.path.expanduser("~/Library/LaunchAgents/com.periodizemyrun.uninstall.plist"))
    try:        # the watcher must be watching this copy's data folder: a second copy on the same computer has none of its own
        with open(UNINSTALL_WATCHER, encoding="utf-8") as f:
            return sys.platform.startswith("linux") and f"PathExists={db.HOME}/uninstall-request" in f.read().splitlines()
    except OSError:
        return False


@app.post("/api/uninstall")
def uninstall():
    """Remove the app, after the app password is typed again. The app never runs a command and takes no path or text from the request:
    it creates one owner-only file holding "keep" or "data". A watcher the installer registered (and the app cannot change) notices
    the file and runs a fixed script. See uninstall-run.sh."""
    j = request.json
    ip, now = request.remote_addr, time.time()
    n, until = FAILS.get(ip, (0, 0))
    if now < until:
        return jsonify(error=f"Too many attempts. Try again in {int((until - now) // 60) + 1} minutes."), 429
    stored = db.get("app_password")
    if not stored:
        return jsonify(error="Set an app password first (on this computer: python web.py --set-password), then try again."), 400
    if not _uninstall_ready():
        return jsonify(error="This install cannot remove itself from Settings. Run the installer once more to enable it, or run ./uninstall.sh."), 400
    if not isinstance(j.get("delete_data"), bool):
        return jsonify(error="Say whether to delete your data."), 400
    pw = j.get("password")
    pw = pw if isinstance(pw, str) and len(pw) <= 256 else ""
    if not hmac.compare_digest(_hash(pw, stored["salt"], stored.get("rounds", 200_000)), stored["hash"]):
        n += 1
        FAILS[ip] = (0, now + LOCK_S) if n >= MAX_FAILS else (n, 0)
        log.warning("Failed uninstall confirmation from %s (%d)", ip, n)
        return jsonify(error="Wrong password."), 403
    FAILS.pop(ip, None)
    flag = os.path.join(db.HOME, "uninstall-request")
    try:
        fd = os.open(flag, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("data\n" if j["delete_data"] else "keep\n")
    except FileExistsError:
        return jsonify(error="A removal is already under way."), 409
    log.warning("Removal requested from %s (delete data: %s)", ip, j["delete_data"])
    return jsonify(ok=True)


@app.errorhandler(404)
def not_found(e):
    return jsonify(error="Not found."), 404


@app.errorhandler(405)
def bad_method(e):
    return jsonify(error="Not allowed."), 405


@app.errorhandler(413)
def too_big(e):
    return jsonify(error="That request is too large."), 413


@app.errorhandler(Exception)
def crashed(e):
    """Never show a stack trace or internal detail to the browser; the detail goes to the log."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify(error=e.name), e.code
    if isinstance(e, ValueError | TypeError | KeyError | OverflowError | AttributeError | IndexError | sqlite3.InterfaceError | sqlite3.ProgrammingError | sqlite3.IntegrityError) \
            and (request.method != "GET" or request.view_args or request.args):
        log.warning("Rejected input on %s %s: %s", request.method, request.path, type(e).__name__)      # input the handler did not expect: refuse it, do not crash
        return jsonify(error="That input could not be understood."), 400
    log.error("Unhandled error on %s: %s", request.path, type(e).__name__)
    return jsonify(error="Something went wrong. The detail is in the log."), 500


def _lock_file(f):
    """Hold an exclusive lock on an open file for the life of the process, on macOS, Linux or Windows."""
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def set_password():
    import getpass
    a = getpass.getpass("Choose an app password (8+ characters): ")
    if len(a) < 8 or a != getpass.getpass("Again: "):
        raise SystemExit("Passwords did not match or were too short. Nothing changed.")
    salt = secrets.token_hex(16)
    db.put("app_password", {"salt": salt, "hash": _hash(a, salt), "rounds": PBKDF2_ROUNDS})
    db.put("sessions", {})          # a new password signs every device out
    print("App password set. Every device must log in again.")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


_FRESH, _PERF = {}, {"key": None, "data": {}}


def _fresh(d, c):
    """Freshness and the night's numbers for one day, remembered until that day's data changes."""
    row = db.rows("SELECT rhr,sleep_h,hrv,sleep_score FROM daily WHERE date>=? AND date<=? ORDER BY date", ((d - dt.timedelta(days=67)).isoformat(), d.isoformat()))
    key = (d.isoformat(), json.dumps(row))
    if _FRESH.get(d.isoformat(), (None,))[0] != key:
        r = engine.readiness(d, c)
        _FRESH[d.isoformat()] = (key, None if r["level"] == "unknown" else {"fresh": r["fresh"], "sleep_score": r["sleep_score"], "sleep_h": r["sleep_h"], "hrv": r["hrv"], "rhr": r["rhr"],
                                                                        "normal": r["normal"], "week": r["week"], "reasons": r["reasons"]})
    return _FRESH[d.isoformat()][1]


def _performance(starts, today, L, c):
    """For each calendar week shown: pace per heartbeat across the whole week's runs against the four weeks before it, as a percentage.

    A week, not a run: one run's pace for its heart rate swings with wind, heat, route and time of day.
    """
    n = db.rows("SELECT COUNT(*) n, MAX(date) m FROM activities WHERE detail IS NOT NULL")[0]
    key = (tuple(s.isoformat() for s in starts), today.isoformat(), n["n"], n["m"])
    if _PERF["key"] == key:
        return _PERF["data"]
    bands = [(h - 5, h + 5) for h in engine.hr_levels(L["hrmax"])["stages"][:4]]
    runs = [r for r in assess.load_runs(min(starts) - dt.timedelta(days=28), today + dt.timedelta(days=1)) if r.get("hr_sec") and assess.usable(r, c)]

    def speeds(rs):
        out = []
        for lo, hi in bands:
            t = [assess.hr_band(r, lo, hi) for r in rs]
            s, m = (sum(x) for x in zip(*t, strict=True)) if t else (0, 0)
            out.append((m / s, s) if s >= 900 else None)
        return out

    data = {}
    for ws in starts:
        if ws > today:
            continue
        wk = speeds([r for r in runs if ws <= r["date"] < ws + dt.timedelta(days=7)])
        ref = speeds([r for r in runs if ws - dt.timedelta(days=28) <= r["date"] < ws])
        num = den = 0.0
        for a, b in zip(wk, ref, strict=True):
            if a and b:
                num += (a[0] / b[0] - 1) * a[1]
                den += a[1]
        if den >= 1800:
            data[ws.isoformat()] = round(100 * num / den, 1)
    _PERF.update({"key": key, "data": data})
    return data


def _sync_status(p, day, tp, adj, c, d, today):
    """Where this day stands with Garmin: on the watch and current, waiting to be sent, or not sent and why."""
    if not day["steps"]:
        return {"state": "none", "text": "Rest day: nothing to send."}
    if d < today:
        return {"state": "past", "text": "Was on your Garmin calendar." if p["garmin_id"] else "Was not sent to Garmin."}
    if not c["push_enabled"]:
        return {"state": "off", "text": "Sending to Garmin is switched off in Settings."}
    if not watch.can_push():
        return {"state": "off", "text": "Garmin is not connected." if watch.name() == "garmin" else
                f"Your runs come from {watch.NAMES[watch.name()]}, which cannot receive workouts; follow the plan from this page."}
    if (d - today).days >= int(c["push_days"]):
        first = d - dt.timedelta(days=int(c["push_days"]) - 1)
        return {"state": "later", "text": f"Not sent yet. The next {c['push_days']} days are kept on your watch; this one goes on {first.day} {first.strftime('%b')}."}
    wk = push.workout(day, tp, c, (adj or {}).get("slow", 0.0)) if tp else None
    h = hashlib.sha256(json.dumps(wk, sort_keys=True).encode()).hexdigest() if wk else None
    if p["garmin_id"] and h == p["pushed_hash"]:
        return {"state": "synced", "text": "On your Garmin calendar and up to date" + (", with today's eased paces." if (adj or {}).get("slow") else ".") + " It reaches the watch at its next sync."}
    if p["garmin_id"]:
        return {"state": "pending", "text": "On your Garmin calendar, but it has changed since. The change goes at the next sync with Garmin."}
    return {"state": "pending", "text": "Not on your Garmin calendar yet. It goes at the next sync with Garmin."}


FORECAST_SPREAD = 0.064


def _estimates(today, model_s, tp, gs, goal, c):
    """Three estimates of a marathon run today, and what the training equation says about the goal (principle 116)."""
    e = estimates.marathon(today, model_s, tp)
    per = assess.MI if c["units"] == "mi" else 1000
    u = c["units"]
    wk = (lambda km: f"{km * 1000 / per:.0f} {u}")
    pc = (lambda s_km: engine.pace(1000 / s_km, u) + "/" + u)
    rows = [{"name": "Threshold pace and endurance", "time": engine.hms(model_s), "from": "The app's own estimate, from your threshold pace and how well you hold pace over distance."}]
    if e["cs"]:
        ef = e["cs"]["efforts"]
        rows.append({"name": "Critical speed", "time": engine.hms(e["cs"]["seconds"]), "low": e["cs"]["low"],
                     "from": f"Your fastest {', '.join(str(x['seconds'] // 60) for x in ef[:-1])} and {ef[-1]['seconds'] // 60} minutes in the last {estimates.CS_WEEKS} weeks give a critical speed of "
                             f"{pc(1000 / e['cs']['speed'])}; a marathon in this time is run at about {estimates.fraction(e['cs']['seconds']):.0%} of it."})
    if e["training"]:
        t = e["training"]
        rows.append({"name": "Training volume and pace", "time": engine.hms(t["seconds"]), "outside": not t["in_range"],
                     "from": f"Your last {estimates.TANDA_WEEKS} weeks: {wk(t['weekly_km'])} a week at an average of {pc(t['pace_s_km'])}."})
    out = {"rows": rows, "middle": engine.hms(e["middle"]) if e["count"] >= 3 else None}
    if gs:
        mon = dt.date.fromisoformat(goal["date"])
        mon -= dt.timedelta(days=mon.weekday())
        lo, hi = (mon - dt.timedelta(weeks=estimates.TANDA_WEEKS)).isoformat(), mon.isoformat()
        tot = {r["monday"]: json.loads(r["summary"])["total"] for r in db.rows("SELECT monday,summary FROM weeks WHERE monday>=? AND monday<?", (lo, hi))}
        tot.update({x["monday"]: x["total"] for x in (db.get("season") or []) if lo <= x["monday"] < hi and x["monday"] not in tot})
        planned = sum(tot.values()) * assess.MI / 1000 / len(tot) if len(tot) == estimates.TANDA_WEEKS else None
        n = estimates.training_for(gs, planned)
        out["goal"] = {"time": goal["goal_time"], "pace": pc(n["pace_s_km"]), "weekly": wk(n["weekly_km"]) if n["weekly_km"] else None,
                       "planned": wk(planned) if planned else None, "planned_time": engine.hms(n["planned_s"]) if planned else None}
    return out


def _ladder(goal_s, goal_miles, st, c):
    """What marathon times near the goal are worth at shorter distances (exponent 1.07, between Riegel's 1.06 and the 1.08 that suits most
    recreational runners), the weekly miles each usually takes, and where the athlete stands today."""
    u = c["units"]
    rungs = []
    for off in (-5, 0, 5, 10):
        t = goal_s + off * 60
        row = {"time": engine.hms(t), "goal": off == 0, "pace": engine.pace(goal_miles * assess.MI / t, u) + "/" + u,
               "miles": round(profile.goal_volume(engine.hms(t), goal_miles) or 0)}
        for name, mi in (("5k", 3.107), ("10mi", 10.0), ("half", 13.109)):
            row[name] = engine.hms(t * (mi / goal_miles) ** 1.07)
        rungs.append(row)
    now = {name: engine.hms(assess.projection(st, c, mi)[0]) for name, mi in (("5k", 3.107), ("10mi", 10.0), ("half", 13.109))}
    return {"rungs": rungs, "now": now}


def _days(c, today, L=None):
    ws = int(c.get("week_start", 0)) % 7
    back = (today.weekday() - ws) % 7
    start, end = today - dt.timedelta(days=back + 7), today + dt.timedelta(days=7 * (int(c["weeks_ahead"]) + 1) - 1 - back)
    starts = [start + dt.timedelta(days=7 * i) for i in range(int(c["weeks_ahead"]) + 2)]
    perf = _performance(starts, today, L, c) if L else {}
    tps = {r["monday"]: r["tp"] for r in db.rows("SELECT monday,tp FROM weeks")}
    plan = {r["date"]: r for r in db.rows("SELECT * FROM plan WHERE date>=? AND date<=?", (start.isoformat(), end.isoformat()))}
    done = {}
    for r in db.rows("SELECT id,date,dist_m,timer_s,avg_hr,name,weather FROM activities WHERE sport='running' AND date>=? AND date<=? ORDER BY dist_m DESC", (start.isoformat(), end.isoformat())):
        a = done.setdefault(r["date"], {"m": 0.0, "s": 0.0, "n": 0, "id": r["id"], "wx": heat.words(heat.of(r), c["units"])})     # the link goes to the day's longest run
        a["m"] += r["dist_m"] or 0
        a["s"] += r["timer_s"] or 0
        a["n"] += 1
    usual = heat.run_hour(today) if c.get("heat_adjust") else None
    fc = heat.forecast(cached_only=True) if usual is not None else None
    walked = assess.day_steps(start, today + dt.timedelta(days=1))
    out, d = [], start
    while d <= end:
        k = d.isoformat()
        p, a = plan.get(k), done.get(k)
        item = {"date": k, "dow": engine.DAYS[d.weekday()], "past": d < today, "today": d == today}
        wx = heat.day_plan(d, usual, f=fc, win=heat.window(d)) if fc and d >= today else None
        if wx:
            item["wx"] = wx
        if p:
            tp = tps.get((d - dt.timedelta(days=d.weekday())).isoformat())
            adj = json.loads(p["adjust"]) if p["adjust"] else None
            planned = dict(p, steps=json.loads(p["steps"]) if p["steps"] else None)
            day = engine.as_run(planned, adj)
            item.update({"type": day["type"], "label": day["label"], "dist": engine.dist(day["miles"], c["units"]) if day["miles"] else "", "miles": p["miles"] or 0,
                         "short": engine.short(day, c["units"]), "week": (d - dt.timedelta(days=d.weekday())).isoformat(),
                         "text": engine.describe(day, tp, c["units"], (adj or {}).get("slow", 0.0)) if tp and day["steps"] else "",
                         "purpose": engine.purpose({"type": day["type"], "label": p["label"], "adjust": adj}),
                         "note": p["note"], "strength": p["strength"], "source": p["source"], "adjust": adj, "on_watch": bool(p["pushed_hash"]),
                         "original": engine.describe(planned, tp, c["units"], 0.0) if tp and day["steps"] and adj and (adj.get("slow") or adj.get("easy")) else "",
                         "sync": _sync_status(p, day, tp, adj, c, d, today)})
            if tp and day["steps"] and not item["past"] and L:
                mins = sum(execution.planned_zones(day["steps"], tp, L["hrmax"])[0]) / 60
                race = p["type"] == "Race"
                item["mins"] = round(mins)
                item["profile"] = engine.shape(day["steps"], tp)
                fu = insights.fuel(mins, c["race_carbs_g_per_h"] if race else insights.note_carbs(p["note"]), int(c["gel_carbs_g"]), race)
                if fu:
                    item["fuel"] = fu
        if a:
            v = a["m"] / a["s"] if a["s"] else None
            item["done"] = {"dist": engine.dist(round(a["m"] / assess.MI, 1), "mi") if c["units"] == "mi" else f"{a['m'] / 1000:.1f} km",
                            "pace": engine.pace(v, c["units"]) + "/" + c["units"] if v else "", "runs": a["n"], "id": a["id"], "weather": a["wx"],
                            "miles": round(a["m"] / assess.MI, 2)}
        if k in walked:
            item["walk"] = walked[k][0] - walked[k][1]      # steps outside runs; today's so far
        if d <= today:
            f = _fresh(d, c)
            if f:
                item["body"] = f
            if k in perf:
                item["week_perf"] = perf[k]      # carried on the first day of each displayed week
        out.append(item)
        d += dt.timedelta(days=1)
    return out


STATE_REUSE_S = 120      # the longest one worked-out answer is reused; it holds times of day, which move on with the clock
_STATE = {"key": None, "body": None}


@app.get("/api/state")
def state():
    """Everything the page shows. An open page asks for this every few seconds and working it out takes seconds on a small
    computer, so the last answer is sent again while nothing has been written to the database, no job has moved on and the
    clock is in the same two minutes."""
    ver = db.version()
    key = ver and (ver, int(time.time() // STATE_REUSE_S), dt.date.today().isoformat(), _local(), json.dumps(jobs.status, sort_keys=True, default=str))
    # the page says which answer it already holds; if that is still the answer, nothing is sent back at all
    tag = '"' + hashlib.sha256(repr(key).encode()).hexdigest()[:24] + '"' if key else None
    if tag and request.headers.get("If-None-Match") == tag:
        return app.response_class(status=304, headers={"ETag": tag})
    if key and _STATE["key"] == key:
        r = app.response_class(_STATE["body"], mimetype="application/json")
    else:
        with db.session():
            r = _state()
        if key and r.status_code == 200:
            _STATE.update(key=key, body=r.get_data())
    if tag and r.status_code == 200:
        r.headers["ETag"] = tag
    return r


def _state():
    c, today = db.cfg(), dt.date.today()
    prof = db.get("profile")
    rs = db.rows("SELECT * FROM races ORDER BY date")
    goal = next((r for r in rs if r["priority"] == "A" and r["date"] >= today.isoformat()), None)
    L = profile.limits(prof, c, goal["miles"] if goal else None, goal.get("goal_time") if goal else None) if prof else None
    mon = today - dt.timedelta(days=today.weekday())
    wk = db.rows("SELECT * FROM weeks WHERE monday=?", (mon.isoformat(),))
    fitness = None
    if wk:
        w, s = wk[0], json.loads(wk[0]["summary"])
        tp = w["tp"]
        fitness = {"threshold": engine.pace(tp, c["units"]) + "/" + c["units"], "zones": {engine.ZONE_NAME[z]: engine.zone_pace(tp, z, c["units"]) for z in assess.ZONES},
                   "evidence": s["tp_why"], "change": (tp / s["tp_prev"] - 1) * 100, "endurance": s["endurance"], "endurance_parts": s["endurance_parts"],
                   "week": {"mode": s["mode"], "total": engine.dist(s["total"], c["units"]), "why": s["why"], "flags": s["flags"], "weeks_to_race": s["weeks_to_race"]},
                   "history": [{"start": x["start"], "dist": engine.dist(round(x["mi"], 1), "mi") if c["units"] == "mi" else f"{x['mi'] * 1.609:.0f} km",
                                "runs": x["runs"], "long": round(x["long"] if c["units"] == "mi" else x["long"] * 1.609, 1), "t_min": round(x["t_min"])} for x in s["weeks"]]}
        if goal:
            st = {"tp": tp, "endurance": s["endurance"]}
            now_s, full_s = assess.projection(st, c, goal["miles"])
            fitness["goal"] = {"name": goal["name"], "date": goal["date"], "days": (dt.date.fromisoformat(goal["date"]) - today).days,
                               "now": engine.hms(now_s), "full": engine.hms(full_s), "target": goal["goal_time"]}
            fc = forecast.forecast(tp, s["endurance"], c, goal, today)
            cp = fc["completion"]
            log_ = db.get("forecast_log") or {}
            # each entry remembers which race it was for, so a change of goal race is never shown as a change in fitness
            # (older entries are bare seconds with no race, and are left out of the comparison)
            prev = [v["s"] for k, v in sorted(log_.items()) if k < mon.isoformat() and isinstance(v, dict) and v.get("race") == goal["id"]]
            cur_e = log_.get(mon.isoformat())
            if not isinstance(cur_e, dict) or cur_e.get("race") != goal["id"] or abs(cur_e["s"] - fc["seconds"]) > 1:
                log_[mon.isoformat()] = {"s": round(fc["seconds"]), "race": goal["id"]}
                db.put("forecast_log", dict(sorted(log_.items())[-30:]))
            gs = None
            if goal["goal_time"]:
                try:
                    parts = [int(x) for x in goal["goal_time"].split(":")]
                    gs = sum(x * 60 ** i for i, x in enumerate(reversed(parts)))
                except ValueError:
                    gs = None
            fitness["goal"]["forecast"] = {
                "time": engine.hms(fc["seconds"]), "all": engine.hms(fc["all"]), "poor": engine.hms(fc["poor"]), "poor_pct": round(fc["poor_share"] * 100),
                "pct": round(cp["value"] * 100), "chosen": cp["chosen"], "history_pct": round(cp["history"] * 100) if cp["history"] is not None else None, "history_weeks": cp["history_weeks"],
                "plan_pct": round(cp["plan"] * 100) if cp["plan"] is not None else None, "plan_days": cp["plan_days"], "plan_weight": round(cp["plan_weight"] * 100),
                "gap": (("behind", engine.hms(fc["seconds"] - gs)) if fc["seconds"] > gs + 1 else ("ahead", engine.hms(gs - fc["seconds"]))) if gs else None,
                "gap_pct": round(100 * (fc["seconds"] - gs) / gs, 1) if gs else None,
                "needs_all": bool(gs and fc["all"] <= gs < fc["seconds"]), "out_of_reach": bool(gs and fc["all"] > gs),
                "change": round(fc["seconds"] - prev[-1]) if prev else None,
                "index_now": round(fc["current_index"], 1), "index_race": round(fc["index"], 1), "proven": round(fc["proven"]["index"], 1),
                "proven_from": fc["proven"]["from"], "proven_date": fc["proven"]["date"]}
            # how far forecasts of this kind usually miss: half of marathon predictions made from shorter running landed within 6.4% (principle 103)
            fitness["goal"]["forecast"]["range"] = [engine.hms(fc["seconds"] * (1 - FORECAST_SPREAD)), engine.hms(fc["seconds"] * (1 + FORECAST_SPREAD))]
            if gs and 20 <= goal["miles"] <= 27:
                fitness["goal"]["ladder"] = _ladder(gs, goal["miles"], st, c)
            if 26 <= goal["miles"] <= 26.4:
                fitness["goal"]["estimates"] = _estimates(today, now_s, tp, gs, goal, c)
            # the race-day forecast week by week, to show whether the gap to the goal is closing
            fitness["goal"]["trend"] = {"goal_s": gs, "race": goal["date"],
                                        "points": [{"monday": k, "s": v["s"], "time": engine.hms(v["s"])} for k, v in sorted((db.get("forecast_log") or {}).items())
                                                   if isinstance(v, dict) and v.get("race") == goal["id"]],
                                        "today": [{"monday": k, "s": v[0], "time": engine.hms(v[0])} for k, v in
                                                  sorted(((db.get("forecast_book") or {}).get(f"{goal['date']}|{round(goal['miles'], 1)}") or {}).items())]}
            if c.get("heat_adjust"):
                rh = heat.at(dt.date.fromisoformat(goal["date"]), 9, cached_only=True)    # race starts are usually around 9
                if rh:
                    fitness["goal"]["heat"] = rh
    # plan against actual, by week, for weeks the app has planned
    comp = []
    for k in range(4, -1, -1):
        a, b = (mon - dt.timedelta(weeks=k)).isoformat(), (mon - dt.timedelta(weeks=k - 1)).isoformat()
        p = db.rows("SELECT SUM(miles) m, SUM(type IN ('Key','Long','Race')) k FROM plan WHERE date>=? AND date<? AND date<?", (a, b, today.isoformat()))[0]
        first = db.rows("SELECT MIN(date) d FROM plan WHERE date>=? AND date<?", (a, b))[0]["d"] or a   # count runs only on days that had a plan
        d = db.rows("SELECT SUM(dist_m) m, COUNT(*) n FROM activities WHERE sport='running' AND date>=? AND date<? AND date<?", (first, b, today.isoformat()))[0]
        if p["m"]:
            comp.append({"week": a, "planned": engine.dist(round(p["m"], 1), c["units"]), "done": engine.dist(round((d["m"] or 0) / assess.MI, 1), c["units"]),
                         "pct": round(100 * (d["m"] or 0) / assess.MI / p["m"]), "runs": d["n"]})
    w = db.rows("SELECT date,weight_kg FROM daily WHERE weight_kg IS NOT NULL AND date>=? ORDER BY date", ((today - dt.timedelta(days=35)).isoformat(),))
    recent = [x["weight_kg"] for x in w if x["date"] >= (today - dt.timedelta(days=7)).isoformat()]
    older = [x["weight_kg"] for x in w if x["date"] < (today - dt.timedelta(days=21)).isoformat()]
    weight = {"now": round(sum(recent) / len(recent), 1), "change": round(sum(recent) / len(recent) - sum(older) / len(older), 1) if older else None} if recent else None
    if youth.limits(c):
        weight = None          # a growing runner is not shown a weight to watch; a real fall is still raised as a health warning
    preds, vo2 = None, None
    if wk:
        tp, s0 = wk[0]["tp"], json.loads(wk[0]["summary"])
        st0 = {"tp": tp, "endurance": s0["endurance"]}
        preds = []
        for name, dm in equiv.DISTANCES + [("50K", 50000.0)]:
            now_s, full_s = assess.projection(st0, c, dm / assess.MI)
            per = assess.MI if c["units"] == "mi" else 1000
            preds.append({"name": name, "now": engine.hms(now_s), "full": engine.hms(full_s), "gap": engine.hms(now_s - full_s) if now_s - full_s >= 5 else None, "pace": engine.pace(per / (now_s / (dm / per)), c["units"]) + "/" + c["units"]})
        g = db.rows("SELECT date, vo2max FROM activities WHERE vo2max IS NOT NULL AND sport='running' ORDER BY date DESC LIMIT 1")
        trend = db.rows("SELECT substr(date,1,4) y, ROUND(AVG(vo2max),1) v FROM activities WHERE vo2max IS NOT NULL AND sport='running' GROUP BY y ORDER BY y")
        vo2 = {"garmin": g[0]["vo2max"] if g else None, "garmin_date": g[0]["date"] if g else None, "by_year": trend}
    aero = None
    if L:
        hl = engine.hr_levels(L["hrmax"])
        nxt = db.rows("SELECT date FROM plan WHERE label='Aerobic test' AND date>=? ORDER BY date LIMIT 1", (today.isoformat(),))
        aero = {"monthly": aerobic.monthly(L, c, today), "tests": aerobic.tests(c["units"]), "relationship": aerobic.relationship(c["units"]),
                   "levels": hl, "lthr": db.get("aero_lthr") or hl["start_lthr"], "next_test": nxt[0]["date"] if nxt else None,
                   "format": c["aero_format"], "peak": db.get("aero_peak_hr"),
                   "test_stages": hl["stages"] if c["aero_format"] == "original" else hl["stages"][:4]}
    res = results.listing(c["units"], everything=True)
    for r in res:
        r["age_grade"] = agegrade.grade(c.get("sex"), c.get("birth_date"), r["date"], r["dist_m"], r["flat_s"]) if r["counts"] else None
    graded = [r for r in res if r["age_grade"]]
    best_grade = max(graded, key=lambda r: r["age_grade"], default=None)
    form, season, lt, climb = None, [], None, None
    focus = []
    if wk and goal:
        s1 = json.loads(wk[0]["summary"])
        longm = max((d["miles"] or 0) for d in db.rows("SELECT miles FROM plan WHERE date>=? AND date<?", (mon.isoformat(), (mon + dt.timedelta(days=7)).isoformat())) or [{"miles": 0}])
        climb = course.climb_target(goal, s1.get("weeks_to_race"), s1["total"], longm, today)
    if wk and L:
        form = insights.form(today, wk[0]["tp"], L["hrmax"])
        focus = insights.focus(today, c, L, wk[0]["tp"], rs, db.rows("SELECT start,end FROM status"), goal) if db.get("setup_done") else []
        for r in db.rows("SELECT monday,mode,summary FROM weeks WHERE monday>=? ORDER BY monday", (mon.isoformat(),)):
            sm = json.loads(r["summary"])
            season.append({"monday": r["monday"], "mode": r["mode"], "total": sm["total"], "long": max((d["miles"] or 0) for d in db.rows("SELECT miles FROM plan WHERE date>=? AND date<?", (r["monday"], (dt.date.fromisoformat(r["monday"]) + dt.timedelta(days=7)).isoformat())) or [{"miles": 0}])})
        last = season[-1]["monday"] if season else ""
        season += [x for x in (db.get("season") or []) if x["monday"] > last]
        k = 1 if c["units"] == "mi" else assess.MI / 1000
        season = [dict(x, total=round(x["total"] * k), long=round(x["long"] * k)) for x in season]
        for x in season:           # races in each week, so the outline can show them
            end = (dt.date.fromisoformat(x["monday"]) + dt.timedelta(days=7)).isoformat()
            x["races"] = [{"name": r["name"], "date": r["date"], "priority": r["priority"]}
                          for r in db.rows("SELECT name,date,priority FROM races WHERE date>=? AND date<? ORDER BY date", (x["monday"], end))]
        g = db.get("garmin_lt")
        if g:
            age = (today - dt.date.fromisoformat(g["date"])).days if g.get("date") else None
            lt = {"pace": engine.pace(g["speed"], c["units"]) + "/" + c["units"], "hr": g.get("hr"), "date": g.get("date"), "used": age is not None and age <= 42,
                  "diff": round(100 * (g["speed"] / wk[0]["tp"] - 1), 1), "app_hr": round(c["threshold_hr_fraction"] * L["hrmax"])}
    sp = assess.steps_summary(today, c)
    steps = {"week": round(sp["week"]), "normal": round(sp["base"]), "yesterday": sp["yesterday"],
             "miles_week": round(sp["week"] * 7 * 0.75 / assess.MI, 1)} if sp else None
    lo = jobs.last_ok()
    return jsonify(
        version=changelog()[0]["version"], project=PROJECT, terms_ok=terms_accepted(), climb=climb, map_tiles=bool(c.get("map_tiles")), reshuffled=db.get("reshuffled") or {}, form=form, focus=focus, season=season, watch_threshold=lt, warnings=(insights.warnings(today, c["units"], c.get("sex"), L["hrmax"] if L else None) + ([{"kind": "shape", "date": today.isoformat(), "text": f"This build peaks at about {_sh['peak']} miles a week with a {_sh['long']}-mile long run, so the long run is over half of several weeks. "
      "That is how the plan shows that your volume is low for the distance and the run-up short: the limit comes from your own recent running, and no longer block has been proven yet. "
      "A longer run-up, a shorter race first, or a goal of finishing comfortably would all fit it better. Volume rises about 6% a week once you are running steadily, and it is held back after a dip."}] if (_sh := insights.shape(db.get("season") or [], goal["miles"] if goal else None)) else []) ) if db.get("setup_done") else [],
        timing=insights.timing(today, L["hrmax"] if L else None, c["sleep_7night_min_h"]) if db.get("setup_done") else None,
        drift=insights.drift_history(today) if db.get("setup_done") else [], best_grade=best_grade, youth=youth.limits(c), about_you={"sex": c.get("sex"), "birth_date": c.get("birth_date"), "gel_carbs_g": c.get("gel_carbs_g")},
        notify_set=bool(vault.get("notify_url")),
        bests=results.bests(today), aerobic=aero, steps=steps, predictions=preds, vo2=vo2, results=[{k: v for k, v in r.items() if k != "index"} for r in res[:150]],
        compliance=comp, weight=weight, can_undo=bool(db.rows("SELECT 1 FROM moves LIMIT 1")), last_move=(db.rows("SELECT a,b FROM moves ORDER BY id DESC LIMIT 1") or [None])[0], has_password=bool(db.get("app_password")), uninstall=_uninstall_ready(),
        update=updates.state() if c.get("update_check", True) else None, update_check=bool(c.get("update_check", True)),
        cross=insights.cross_training(today), scorecard=insights.scorecard(c, today), heat={"on": bool(c.get("heat_adjust")), "window": heat.window(), "window_weekend": _w if (_w := db.get("run_window_weekend")) and heat._win(_w) else None, "located": bool((db.get("heat_forecast") or {}).get("loc")),
              "today": heat.at(today, heat.today_hour(today), cached_only=True) if c.get("heat_adjust") else None,
              "exposure": heat.exposure(today)}, met_warnings=_warnings(today),
        setup_done=bool(db.get("setup_done")), setup_seen=bool(db.get("setup_seen")), setup_started=bool(db.rows("SELECT 1 FROM jobs WHERE kind='setup' LIMIT 1")), watch={"source": watch.name(), "name": watch.NAMES[watch.name()], "connected": watch.connected(), "can_push": watch.can_push(),
               "recovery": watch.has_recovery_data(), "fit_folder": db.get("fit_folder") or "", "coros": coros.connected(), "local": _local()}, garmin={"connected": garmin.has_tokens(), "name": db.get("garmin_name"), "history": rawsync.status()},
        on_feet=bool(goal and (goal["miles"] > 30 or (goal.get("climb_m") and goal["climb_m"] / goal["miles"] >= 16))), streak=_streak(mon, today), felt=db.get("felt") or {}, pain=db.get("pain") or {}, pain_note=engine.pain_state(today, db.get("pain") or {})["note"], what_if=_what_if(c, today), job=jobs.status, last_run=lo.isoformat(timespec="minutes") if lo else None, last_run_at=db.utc_iso(lo), server_now=db.utc_iso(dt.datetime.now()), sync_age_h=max(0.0, round((dt.datetime.now() - lo).total_seconds() / 3600, 1)) if lo else None, stale=bool(lo and (dt.datetime.now() - lo).days >= 7),
        settings={k: (vault.get("notify_url") or "") if k == "notify_url" else c.get(k) for k in SETTINGS}, limits=L, profile=prof, races=[{k: v for k, v in r.items() if k != "course"} | {"has_course": bool(r.get("course"))} for r in rs], statuses=db.rows("SELECT * FROM status ORDER BY start DESC"),
holiday_modes=engine.HOLIDAY_MODES, recovery_modes=engine.RECOVERY_MODES, fitness=fitness,
        backups=backup.listing()[:20], auto_backup=c["auto_backup"],
        week_info={r["monday"]: {"mode": r["mode"], "total": engine.dist(json.loads(r["summary"])["total"], c["units"]), "final": bool(r["final"])}
                   for r in db.rows("SELECT monday,mode,final,summary FROM weeks WHERE monday>=?", ((mon - dt.timedelta(days=7)).isoformat(),))}, readiness=db.get("readiness"), days=_days(c, today, L) if db.get("setup_done") else [], today=today.isoformat(),
        remote=not _local())


@app.post("/api/garmin/login")
def garmin_login():
    j = request.json or {}
    try:
        return jsonify(result=garmin.start_login(j.get("email", "").strip(), j.get("password", "")))
    except Exception as e:
        log.error("Garmin login failed: %s: %s", type(e).__name__, scrub(str(e))[:200])
        return jsonify(error="Garmin login failed. Check your email and password and try again. The reason is in the log."), 400


@app.post("/api/garmin/mfa")
def garmin_mfa():
    try:
        return jsonify(result=garmin.finish_mfa((request.json or {}).get("code", "").strip()))
    except Exception as e:
        log.error("Garmin two-step login failed: %s: %s", type(e).__name__, scrub(str(e))[:200])
        return jsonify(error="Code not accepted. Check it and try again. The reason is in the log."), 400


@app.post("/api/settings")
def settings():
    j = request.json or {}
    for k in SETTINGS:
        if k in j and not VALID[k](j[k]):
            return jsonify(error=f"That value for {k.replace('_', ' ')} is not allowed."), 400
    for k in SETTINGS:
        if k in j and k == "notify_url":       # the address can contain a private topic, so it is kept encrypted
            url = (j[k] or "").strip()
            if url and not jobs.safe_url(url):
                return jsonify(error="That notification address is not allowed. Use an https address that is not this computer."), 400
            vault.put("notify_url", url or None)
        elif k in j:
            db.put(k, j[k])
    if "sex" in j:
        db.put("sex", j["sex"] if j["sex"] in ("M", "F") else None)
    if "birth_date" in j:
        try:
            b = dt.date.fromisoformat(j["birth_date"]) if j["birth_date"] else None
            if b and not dt.date(1900, 1, 1) <= b <= dt.date.today():
                raise ValueError
        except (ValueError, TypeError):
            return jsonify(error="That date of birth is not a valid date."), 400
        db.put("birth_date", b.isoformat() if b else None)
    if "gel_carbs_g" in j:
        try:
            db.put("gel_carbs_g", min(max(int(j["gel_carbs_g"]), 10), 60))
        except (ValueError, TypeError):
            return jsonify(error="Carbohydrate per gel must be a number of grams."), 400
    if "auto_backup" in j:
        db.put("auto_backup", bool(j["auto_backup"]))
    if "map_tiles" in j:
        db.put("map_tiles", bool(j["map_tiles"]))
    if "update_check" in j:
        db.put("update_check", bool(j["update_check"]))
    if "update_channel" in j:
        if j["update_channel"] not in ("stable", "beta"):
            return jsonify(error="The update channel is stable or beta."), 400
        db.put("update_channel", j["update_channel"])
        log.info("Update channel: %s", j["update_channel"])
        if db.get("update_check", True):
            updates.check()
    if "heat_adjust" in j:
        db.put("heat_adjust", bool(j["heat_adjust"]))
        log.info("Weather switched %s", "on" if j["heat_adjust"] else "off")
        if db.get("setup_done"):
            jobs.start("readiness")
    for key in ("run_window", "run_window_weekend"):
        if key in j:
            w = j[key]
            if w is not None and not (isinstance(w, list) and len(w) == 2 and all(_is_int(x, 0, 23) for x in w) and w[0] <= w[1]):
                return jsonify(error="A running window is an earliest and a latest start hour, between 0 and 23, earliest first."), 400
            db.put(key, w)
            log.info("Running window (%s): %s", "weekends" if key.endswith("weekend") else "weekdays", f"{w[0]}:00 to {w[1]}:00" if w else "not set")
            if db.get("setup_done") and db.get("heat_adjust"):
                jobs.start("readiness")      # today's heat easing uses the hour inside the window
    if set(j) <= {"auto_backup", "sex", "birth_date", "gel_carbs_g", "map_tiles", "heat_adjust", "run_window", "run_window_weekend", "update_check", "update_channel"}:
        return jsonify(ok=True)       # nothing here changes the plan
    sr = j.get("seed_race")
    if isinstance(sr, dict) and _is_num(sr.get("miles"), 0.5, 200) and _is_num(sr.get("time_s"), 120, 400_000):
        db.put("seed_threshold", float(sr["miles"]) * assess.MI / float(sr["time_s"]) / assess.race_factor(float(sr["miles"])))
    log.info("Settings changed: %s", ", ".join(k for k in SETTINGS if k in j))
    if db.get("setup_done"):
        jobs.start("replan")
    return jsonify(ok=True)


@app.post("/api/races")
def race_save():
    j = request.json or {}
    try:
        day = dt.date.fromisoformat(str(j["date"]))
        miles = float(j["miles"])
    except (KeyError, ValueError, TypeError):
        return jsonify(error="A race needs a date and a distance."), 400
    if not (dt.date(1990, 1, 1) <= day <= dt.date.today() + dt.timedelta(days=5 * 366)):
        return jsonify(error="The race date must be between 1990 and five years from now."), 400
    if not 0.5 <= miles <= 200:
        return jsonify(error="The distance must be between 0.5 and 200 miles."), 400
    y = youth.limits(db.cfg())
    if y and miles > y["race"] and day >= dt.date.today():
        return jsonify(error=f"At {y['age']}, the longest race this app plans for is {'a half marathon' if y['race'] > 13 else '10K' if y['race'] > 6 else '5K'}."), 400
    name, prio, goal = j.get("name") or "Race", j.get("priority") or "A", j.get("goal_time") or None
    if not isinstance(name, str) or len(name) > 120:
        return jsonify(error="The race name must be text of up to 120 characters."), 400
    if prio not in ("A", "B", "C"):
        return jsonify(error="The priority must be a goal race, a tune-up or a race to train through."), 400
    if goal is not None and not (isinstance(goal, str) and re.fullmatch(r"(\d{1,2}:)?[0-5]?\d:[0-5]\d", goal.strip())):
        return jsonify(error="The goal time must look like 3:00:00 or 39:30."), 400
    if j.get("id") is not None and not (isinstance(j["id"], int) and not isinstance(j["id"], bool)):
        return jsonify(error="bad race id"), 400
    args = (name.strip() or "Race", day.isoformat(), miles, prio, goal.strip() if goal else None)
    if j.get("id"):
        db.run("UPDATE races SET name=?,date=?,miles=?,priority=?,goal_time=? WHERE id=?", args + (j["id"],))
    else:
        db.run("INSERT INTO races(name,date,miles,priority,goal_time) VALUES(?,?,?,?,?)", args)
    log.info("Race saved: %s on %s", args[0], args[1])
    if db.get("setup_done"):
        jobs.start("replan")
    return jsonify(ok=True)


@app.post("/api/races/<int:rid>/course")
def race_course(rid):
    """Attach a course to a race: an elevation profile read from a GPX file in the browser, or just the total climb."""
    j = request.json or {}
    if not db.rows("SELECT 1 FROM races WHERE id=?", (rid,)):
        return jsonify(error="No such race."), 404
    try:
        if j.get("points"):
            prof = course.clean(j["points"])
            db.run("UPDATE races SET course=?, climb_m=? WHERE id=?", (json.dumps(prof), course.climb(prof), rid))
        elif "climb_m" in j:
            cm = float(j["climb_m"]) if j["climb_m"] not in (None, "") else None
            if cm is not None and not 0 <= cm <= 30000:
                raise ValueError("Climb must be between 0 and 30,000 metres.")
            db.run("UPDATE races SET climb_m=?, course=NULL WHERE id=?", (cm, rid))
        else:
            db.run("UPDATE races SET course=NULL, climb_m=NULL WHERE id=?", (rid,))
    except ValueError as e:
        return jsonify(error=_why(e, "That course could not be read.")), 400
    except TypeError:
        return jsonify(error="That course could not be read."), 400
    return jsonify(ok=True)


@app.get("/api/races/<int:rid>/pacing")
def race_pacing(rid):
    r = db.rows("SELECT * FROM races WHERE id=?", (rid,))
    if not r or not r[0]["course"]:
        return jsonify(error="Add the course (a GPX file) to this race first."), 404
    r, c = r[0], db.cfg()

    def secs(text):
        try:
            p = [int(x) for x in (text or "").split(":")]
            return sum(x * 60 ** i for i, x in enumerate(reversed(p))) if 1 < len(p) <= 3 else None
        except ValueError:
            return None

    target, source = secs(request.args.get("time")), "the time you entered"
    if not target:
        target, source = secs(r["goal_time"]), "your goal time"
    if not target:
        wk = db.rows("SELECT tp, summary FROM weeks ORDER BY monday DESC LIMIT 1")
        if not wk:
            return jsonify(error="Enter a target time."), 400
        target, source = assess.projection({"tp": wk[0]["tp"], "endurance": json.loads(wk[0]["summary"])["endurance"]}, c, r["miles"])[0], "what you could run today"
    if not 300 <= target <= 400_000:
        return jsonify(error="That target time is not possible."), 400
    out = course.pacing(json.loads(r["course"]), r["miles"], target, c["units"])
    out.update({"race": r["name"], "date": r["date"], "source": source, "ultra": r["miles"] > 27})
    return jsonify(out)


@app.delete("/api/races/<int:rid>")
def race_delete(rid):
    db.run("DELETE FROM races WHERE id=?", (rid,))
    if db.get("setup_done"):
        jobs.start("replan")
    return jsonify(ok=True)


@app.post("/api/results")
def result_save():
    j = request.json or {}
    try:
        dt.date.fromisoformat(j["date"])
        dist_m, time_s = float(j["miles"]) * assess.MI, float(j["time_s"])
        if not (400 <= dist_m <= 400_000 and 60 <= time_s <= 200_000):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        return jsonify(error="A result needs a date, a distance and a time."), 400
    if j.get("id"):      # correcting a result: its name, time, and whether it counts toward fitness numbers
        db.run("UPDATE results SET date=?,name=?,dist_m=?,time_s=?,counts=?,note=COALESCE(?,note) WHERE id=?",
               (j["date"], (j.get("name") or "Race")[:80], dist_m, time_s, 0 if j.get("off_road") else 1, j.get("note"), int(j["id"])))
    else:
        db.run("INSERT INTO results(date,name,dist_m,time_s,source,counts,note) VALUES(?,?,?,?,'entered',?,?)",
               (j["date"], (j.get("name") or "Race")[:80], dist_m, time_s, 0 if j.get("off_road") else 1, (j.get("note") or "")[:400]))
    log.info("Race result added: %s", j["date"])
    return jsonify(ok=True)


@app.post("/api/results/import")
def result_import():
    try:
        out = results.import_csv((request.json or {}).get("csv") or "")
    except ValueError as e:
        return jsonify(error=_why(e)), 400
    log.info("Race log imported: %s", out)
    if db.get("setup_done"):
        jobs.start("replan")
    return jsonify(out)


@app.delete("/api/results/<int:rid>")
def result_delete(rid):
    db.run("UPDATE results SET hidden=1 WHERE id=?", (rid,))   # hidden, not deleted, so a found result does not come back
    return jsonify(ok=True)


@app.post("/api/aerobic")
def aero_save():
    """Enter a Aerobic test by hand: a date and, for each stage, the heart rate and the time for 2400 m."""
    j = request.json or {}
    try:
        dt.date.fromisoformat(j["date"])
        metres = 2400.0 if db.get("aero_format") == "original" else assess.MI
        stages = [{"hr": int(s["hr"]), "s_per_mi": round(float(s["time_s"]) / metres * assess.MI)} for s in j["stages"] if s.get("time_s")]
        if len(stages) < 2 or any(not (90 <= s["hr"] <= 220 and 240 <= s["s_per_mi"] <= 1200) for s in stages):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        return jsonify(error="Enter a date and at least two stages, each with its heart rate and 2400 m time."), 400
    db.run("INSERT OR REPLACE INTO aerobic_tests(date,stages,source) VALUES(?,?,'entered')", (j["date"], json.dumps(stages)))
    log.info("Aerobic test entered for %s", j["date"])
    return jsonify(ok=True)


@app.delete("/api/aerobic/<date>")
def aero_delete(date):
    db.run("DELETE FROM aerobic_tests WHERE date=?", (date,))
    return jsonify(ok=True)


FELT = ("easy", "fine", "hard", "wrecked")


def _streak(mon, today):
    """How many whole weeks in a row, counting back from last week, you ran 90% or more of the miles planned. Weeks the app did not plan end it."""
    n = 0
    for k in range(1, 27):
        a, b = (mon - dt.timedelta(weeks=k)).isoformat(), (mon - dt.timedelta(weeks=k - 1)).isoformat()
        planned = db.rows("SELECT SUM(miles) m FROM plan WHERE date>=? AND date<?", (a, b))[0]["m"]
        if not planned:
            break
        done = db.rows("SELECT SUM(dist_m) m FROM activities WHERE sport='running' AND date>=? AND date<?", (a, b))[0]["m"] or 0
        if done / assess.MI < 0.9 * planned:
            break
        n += 1
    return n


def _what_if(c, today):
    """How tonight's sleep would change tomorrow's session, only when tomorrow has fast running and daily adjustment is on."""
    if not (db.get("setup_done") and c.get("daily_adjust") and c.get("readiness_response", 50) > 0):
        return None
    row = db.rows("SELECT type,steps FROM plan WHERE date=?", ((today + dt.timedelta(days=1)).isoformat(),))
    steps = json.loads(row[0]["steps"]) if row and row[0]["steps"] else []
    if not row or row[0]["type"] == "Race" or not any((s[0] == "d" and s[2] in engine.QUALITY) or s[0] == "r" for s in steps):
        return None
    try:
        return engine.what_if_sleep(today, c)
    except Exception:
        log.error("what-if failed", exc_info=True)
        return None


@app.post("/api/pain")
def pain_save():
    """One tap after a run: where it hurt, or 'none'. Optional, kept for 14 days, and used by engine.pain_state."""
    j = request.json or {}
    site = j.get("site")
    try:
        day = dt.date.fromisoformat(j.get("date") or "")
    except ValueError:
        return jsonify(error="Check the date."), 400
    today = dt.date.today()
    if (site not in engine.PAIN_SITES and site != "none") or not (today - dt.timedelta(days=3) <= day <= today):
        return jsonify(error="Say where it hurt, or none, for a run in the last three days."), 400
    kept = {k: v for k, v in (db.get("pain") or {}).items() if k >= (today - dt.timedelta(days=14)).isoformat()}
    kept[day.isoformat()] = site
    db.put("pain", kept)
    jobs.start("readiness")
    return jsonify(ok=True)


@app.post("/api/felt")
def felt_save():
    """One tap after a run: how it felt. Optional, never asked twice for a day, and kept for 14 days. Only 'wrecked' counts as a
    recovery sign, in the same way as a very hard effort rating on the watch (principle 92)."""
    j = request.json or {}
    rating = j.get("rating")
    try:
        day = dt.date.fromisoformat(j.get("date") or "")
    except ValueError:
        return jsonify(error="Check the date."), 400
    today = dt.date.today()
    if rating not in FELT or not (today - dt.timedelta(days=3) <= day <= today):
        return jsonify(error="Rate a run from the last three days: easy, fine, hard or wrecked."), 400
    kept = {k: v for k, v in (db.get("felt") or {}).items() if k >= (today - dt.timedelta(days=14)).isoformat()}
    kept[day.isoformat()] = rating
    db.put("felt", kept)
    jobs.start("readiness")      # tomorrow's session and today's readiness take the rating into account straight away
    return jsonify(ok=True)


@app.post("/api/status")
def status_save():
    j = request.json or {}
    if j.get("id") and not j.get("edit"):
        db.run("UPDATE status SET end=? WHERE id=?", (j.get("end") or dt.date.today().isoformat(), j["id"]))
        log.info("Status %s ended", j["id"])
    else:
        if j.get("kind") not in ("sick", "injured", "holiday", "recovering", "travel", "busy"):
            return jsonify(error="Choose sick, injured, recovering, holiday, work trip or too busy."), 400
        mode = j.get("mode") if j["kind"] in ("holiday", "recovering") else None
        if j["kind"] == "holiday" and mode not in engine.HOLIDAY_MODES:
            return jsonify(error="Choose how you want to run on holiday."), 400
        if j["kind"] == "recovering" and mode not in engine.RECOVERY_MODES:
            return jsonify(error="Choose how you want to run while recovering."), 400
        try:
            start = dt.date.fromisoformat(j.get("start") or dt.date.today().isoformat())
            end = dt.date.fromisoformat(j["end"]) if j.get("end") else None
        except ValueError:
            return jsonify(error="Check the dates."), 400
        if end and end < start:
            return jsonify(error="The end date is before the start date."), 400
        vals = (j["kind"], start.isoformat(), end.isoformat() if end else None, (j.get("note") or "")[:120], mode)
        if j.get("id"):
            db.run("UPDATE status SET kind=?,start=?,end=?,note=?,mode=? WHERE id=?", vals + (j["id"],))
            log.info("Status %s edited", j["id"])
        else:
            db.run("INSERT INTO status(kind,start,end,note,mode) VALUES(?,?,?,?,?)", vals)
            log.info("Status recorded: %s from %s", j["kind"], j.get("start"))
    jobs.start("replan")
    return jsonify(ok=True)


@app.delete("/api/status/<int:sid>")
def status_delete(sid):
    db.run("DELETE FROM status WHERE id=?", (sid,))
    jobs.start("replan")
    return jsonify(ok=True)


def _hard_warning(today):
    hard = {r["date"] for r in db.rows("SELECT date FROM plan WHERE type IN ('Key','Long','Race') AND date>=?", (today,))}
    return next((f"Two hard days are now back to back ({d} and the day after). Consider an easy day between them."
                 for d in sorted(hard) if (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat() in hard), None)


def _ran_on(day):
    return sum(r["dist_m"] for r in db.rows("SELECT dist_m FROM activities WHERE sport='running' AND date=? AND dist_m>0", (day,))) >= 1609


def _makeup_refusal(a, b, today):
    """A move that touches a past day is allowed only as a make-up: yesterday's planned run, not run, swapped with today's session before
    today has been run. None when allowed, else the reason. Any other past day is history and stays as it was."""
    yday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    if {a, b} != {yday, today}:
        return "Only today and future days can be moved, or yesterday's missed run onto today."
    p = db.rows("SELECT type,label FROM plan WHERE date=?", (yday,))
    if not p or p[0]["type"] in (None, "Rest", "Race"):
        return "Yesterday had no run to move."
    if engine.is_club(p[0]):
        return "A club session cannot be made up on another day."
    if _ran_on(yday):
        return "You ran yesterday, so there is nothing to make up."
    if _ran_on(today):
        return "You have already run today."
    if (db.get("reshuffled") or {}).get(yday):
        return "Yesterday's session has already been moved to a later day this week."
    return None


@app.post("/api/plan/move")
def move():
    j = request.json or {}
    a, b, today = j.get("from"), j.get("to"), dt.date.today().isoformat()
    if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
        return jsonify(error="Only today and future days can be moved."), 400
    if a < today or b < today:
        why = _makeup_refusal(a, b, today)
        if why:
            return jsonify(error=why), 400
    if not jobs.swap(a, b):
        return jsonify(error="No plan for that day."), 400
    db.run("INSERT INTO moves(a,b) VALUES(?,?)", (a, b))
    log.info("Sessions swapped: %s and %s", a, b)
    jobs.start("push")
    return jsonify(ok=True, warning=_hard_warning(today))


@app.post("/api/plan/undo")
def undo():
    m = db.rows("SELECT * FROM moves ORDER BY id DESC LIMIT 1")
    if not m:
        return jsonify(error="Nothing to undo."), 400
    jobs.swap(m[0]["a"], m[0]["b"])
    db.run("DELETE FROM moves WHERE id=?", (m[0]["id"],))
    if not db.rows("SELECT 1 FROM moves WHERE a IN (?,?) OR b IN (?,?)", (m[0]["a"], m[0]["b"]) * 2):
        db.run("UPDATE plan SET source='auto' WHERE date IN (?,?)", (m[0]["a"], m[0]["b"]))
    log.info("Move undone: %s and %s", m[0]["a"], m[0]["b"])
    jobs.start("push")
    return jsonify(ok=True)


@app.get("/api/export")
def export():
    """A zip with a copy of the database (login secrets removed) and the plan as JSON."""
    buf = io.BytesIO(backup.portable())
    log.info("Backup downloaded")
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"periodize-backup-{dt.date.today()}.zip")


@app.post("/api/setup/finish")
def setup_finish():
    """The athlete has seen the summary at the end of the first-run wizard."""
    db.put("setup_seen", True)
    return jsonify(ok=True)


@app.get("/api/updates")
def updates_state():
    return jsonify(updates.state())


@app.post("/api/updates")
def updates_act():
    """check | install | choose | dismiss. Installing or choosing restarts the app into that version."""
    j = request.json or {}
    act, v = j.get("action"), j.get("version")
    try:
        if act == "check":
            updates.check()
        elif act == "dismiss":
            db.put("update_dismissed", str(v)[:20])
        elif act in ("install", "choose"):
            if jobs.status["running"]:
                return jsonify(error="Wait for the current update to finish, then try again."), 409
            (updates.install if act == "install" else updates.choose)(v)
            updates.restart_soon()
            return jsonify(ok=True, restarting=True)
        else:
            return jsonify(error="Unknown action."), 400
    except ValueError as e:
        return jsonify(error=_why(e)), 400
    except (requests.RequestException, OSError) as e:
        log.error("Update failed: %s", type(e).__name__)
        return jsonify(error="The update could not be completed. Nothing was changed."), 400
    return jsonify(updates.state())


@app.post("/api/watch")
def watch_source():
    """Choose where runs come from. The folder for FIT files can only be set from the computer the app runs on."""
    j = request.json or {}
    src = j.get("source")
    if src not in watch.SOURCES:
        return jsonify(error="Unknown source."), 400
    if src == "fitfolder":
        folder = j.get("fit_folder")
        if folder is not None:
            if not _local():
                return jsonify(error="The folder can only be chosen on the computer Periodize My Run runs on."), 403
            folder = os.path.abspath(os.path.expanduser(str(folder).strip()))[:500]
            if not os.path.isdir(folder):
                return jsonify(error="That folder was not found."), 400
            db.put("fit_folder", folder)
        if not db.get("fit_folder"):
            return jsonify(error="Choose the folder first."), 400
    if src == "coros" and not coros.connected():
        return jsonify(error="Sign in to COROS first."), 400
    db.put("watch_source", src)
    log.info("Runs now come from %s", watch.NAMES[src])
    if db.get("setup_done"):
        jobs.start("daily")
    return jsonify(ok=True)


@app.post("/api/coros/login")
def coros_login():
    j = request.json or {}
    try:
        return jsonify(result=coros.login(str(j.get("email") or "").strip(), str(j.get("password") or "")))
    except ValueError as e:
        return jsonify(error=_why(e)), 400
    except (coros.Unrecognised, requests.RequestException) as e:
        log.error("COROS sign-in failed: %s", type(e).__name__)
        return jsonify(error="COROS did not accept the sign-in. Check the email and password, and that the account has signed in to COROS's Training Hub before."), 400


@app.post("/api/coros/disconnect")
def coros_disconnect():
    coros.disconnect()
    return jsonify(ok=True)


@app.post("/api/garmin/disconnect")
def garmin_disconnect():
    garmin.disconnect()
    return jsonify(ok=True)


@app.post("/api/run")
def run_now():
    kind = (request.json or {}).get("kind", "daily")
    if kind not in ("setup", "daily", "replan", "readiness", "push"):
        return jsonify(error="unknown job"), 400
    return jsonify(started=jobs.start(kind))


def learned(c, L):
    """The model values taken from this athlete's own data, with how much data each rests on."""
    m = db.get("model") or {}

    def line(key, text_learned, text_default):
        v = m.get(key)
        if not v:
            return "Not calculated yet."
        return text_learned(v) if v["learned"] else text_default(v)

    out = [
        line("threshold_correction",
             lambda v: f"Your races come out at {v['value']:.2f} times what your pace-to-heart-rate line predicts, measured in the four weeks before {v['n']} of your races. Your threshold estimate is corrected by that.",
             lambda v: "Threshold from heart rate: read straight from your own pace-to-heart-rate line, with no correction yet. It is checked against your races once one has four weeks of detailed runs before it."),
        line("distance_slope",
             lambda v: (f"Across {v['n']} of your race results, your race fitness changes by {v['value']:+.2f} index points for each step of 2.7 times the distance: "
                        + ("you are relatively stronger at shorter races" if v["value"] < -0.3 else "you are relatively stronger at longer races" if v["value"] > 0.3 else "you race evenly across distances")
                        + ". Predictions use this profile."),
             lambda v: f"Your profile across distances: not enough race results yet ({v['n']} usable; needs 4 across two distances in a year). Predictions assume you race evenly across distances."),
        line("slow_per_point",
             lambda v: f"On mornings with poor recovery you have run {v['value']:.1%} slower per heartbeat for each readiness point, measured on {v['n']} such runs. That is how much today's fast running is eased.",
             lambda v: f"Easing per readiness point: using the general value {v['value']:.1%}. It becomes yours after 8 runs on poor-recovery mornings ({v['n']} so far) and 20 on normal ones."),
    ]
    if L:
        out.append(f"From your history: maximum heart rate {L['hrmax']}, peak week {engine.dist(L['peak_miles'], c['units'])}, longest long run {engine.dist(L['long_run_cap_specific'], c['units'])}.")
    out.append("Your normal ranges for sleep, HRV, resting heart rate and steps are recalculated every day from your last 8 weeks. A value counts as poor when it is unusual for you, not when it crosses a fixed number.")
    out.append("Race results from the last 26 weeks carry forward as evidence of fitness, faded 0.15% a week if you have kept your training up since, 0.5% a week if it has dropped.")
    tr = db.get("altitude_trust") or {}
    for dev, v in tr.items():
        name = dev.split("-")[0] or "watch"
        out.append(f"Altitude from your {name}: " + (f"trusted (on {v['runs']} loop runs it returned to within {v['median']:g} m of where it started), so hilly runs are grade-adjusted."
                   if v["trusted"] else f"not trusted (on {v['runs']} loop runs it was typically {v['median']:g} m out at the finish), so its hilly runs are left out of pace-at-heart-rate comparisons instead of being adjusted."))
    if m.get("updated"):
        out.append(f"Last recalculated {m['updated']}. It is redone after every sync.")
    return out


PROJECT = {"url": "https://github.com/romahony26/periodize-my-run",
           "support": "https://buymeacoffee.com/romahony"}      # the maintainer's Buy Me a Coffee page; the link is hidden when empty
_TRENDS = {"key": None, "data": None}


def _walking(today):
    try:
        return walking.summary(today)
    except Exception as e:          # a card that cannot be worked out must not take the Fitness page down with it
        log.warning("Walking and fitness could not be worked out (%s)", type(e).__name__)
        return None


@app.get("/api/trends")
def trends_view():
    """Speed, endurance base, durability, steps and recovery over time, each with its direction. Cached until the next sync."""
    c, today = db.cfg(), dt.date.today()
    lo = jobs.last_ok(("setup", "daily", "replan", "readiness", "push"))
    key = (today.isoformat(), lo.isoformat() if lo else None, c["units"])
    if _TRENDS["key"] != key:
        _c, prof, rs, L = jobs.context()
        if not prof or not L:
            return jsonify(error="Not enough data yet."), 404
        hist = trends.history(_c, L, today)
        _TRENDS["data"] = {"speed": trends.speed(c, hist), "base": trends.base(hist), "durability": trends.durability(today),
                           "steps": trends.steps(today), "recovery": trends.recovery(today), "walking": _walking(today),
                           "predictions": trends.prediction_change(_c, hist, trends.all_distances()),
                           "races": trends.race_check(_c, L, today)}
        _TRENDS["key"] = key
    return jsonify(_TRENDS["data"])


@app.get("/api/backups")
def backups():
    return jsonify({"backups": backup.listing()})


@app.post("/api/backups")
def backup_now():
    """Make a backup, or restore one. Restores: what full|config|plan."""
    j = request.json or {}
    try:
        if j.get("restore"):
            what = j.get("what") or "full"
            backup.restore(j["restore"], what)
            done = what
            _FRESH.clear()
            _PERF["key"] = None
            jobs.start("replan" if done == "config" else "push")
            return jsonify(ok=True, restored=done)
        return jsonify(ok=True, made=backup.make(dt.datetime.now().strftime("%H%M%S")))
    except ValueError as e:
        return jsonify(error=_why(e)), 400
    except RuntimeError as e:
        log.error("Backup failed: %s", scrub(str(e))[:200])
        return jsonify(error="The backup could not be made or restored. The reason is in the log."), 400


@app.get("/api/calendar.ics")
def calendar_file():
    return app.response_class(calfile.ics(db.cfg()), mimetype="text/calendar", headers={"Content-Disposition": "attachment; filename=periodize.ics"})


@app.get("/api/workouts.zip")
def workout_files():
    """The coming days' runs as FIT workout files, for watches other than Garmin."""
    import io
    import re
    import zipfile

    import fitworkout
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for date, w in push.planned_workouts(db.cfg()):
            z.writestr(f"{date} {re.sub(r'[^A-Za-z0-9 ._-]', '', w['workoutName'])}.fit", fitworkout.build(w))
    return app.response_class(buf.getvalue(), mimetype="application/zip", headers={"Content-Disposition": "attachment; filename=periodize-workouts.zip"})


@app.post("/api/notify/test")
def notify_test():
    if not vault.get("notify_url"):
        return jsonify(error="Save a daily message address first."), 400
    jobs.notify(jobs.today_message() or "Periodize My Run test message: this is where your morning session will arrive.")
    return jsonify(ok=True)


@functools.cache
def changelog():
    """Every version from CHANGELOG.md, newest first: [{version, date, sections: [{title, items}]}]."""
    out = []
    with open(os.path.join(HERE, "CHANGELOG.md"), encoding="utf-8") as f:
        for line in f:
            line = line.rstrip()
            if line.startswith("## "):
                v, _, d = line[3:].partition(" - ")
                out.append({"version": v.strip(), "date": d.strip(), "sections": []})
            elif line.startswith("### ") and out:
                out[-1]["sections"].append({"title": line[4:].strip(), "items": []})
            elif line.startswith("- ") and out and out[-1]["sections"]:
                out[-1]["sections"][-1]["items"].append(line[2:].strip())
    return out


TERMS_VERSION = 1


def terms_accepted():
    return (db.get("terms_accepted") or {}).get("version") == TERMS_VERSION


@app.get("/api/terms")
def terms_text():
    with open(os.path.join(HERE, "DISCLAIMER.md"), encoding="utf-8") as f:
        return jsonify(version=TERMS_VERSION, accepted=terms_accepted(), text=f.read())


@app.post("/api/terms")
def terms_accept():
    if (request.json or {}).get("accept") is not True:
        return jsonify(error="Tick the box to accept the terms."), 400
    db.put("terms_accepted", {"version": TERMS_VERSION, "at": dt.datetime.now().isoformat(timespec="seconds")})
    log.info("Terms of use version %d accepted", TERMS_VERSION)
    return jsonify(ok=True)


@app.get("/api/changelog")
def changelog_page():
    return jsonify(versions=changelog())


@app.get("/api/recovery")
def recovery_page():
    """The Recovery page: last night, the habits behind it, the illness watch and what to do today and tonight. Reads the database only."""
    if not db.get("setup_done"):
        return jsonify(error="Finish setup first."), 409
    return jsonify(recovery.report())


@app.get("/api/history")
def history():
    c = db.cfg()
    prof = db.get("profile")
    if not prof:
        return jsonify(sessions=[], weeks=[], average=None, count=0)
    goal = db.rows("SELECT miles FROM races WHERE priority='A' AND date>=? ORDER BY date LIMIT 1", (dt.date.today().isoformat(),))
    return jsonify(execution.history(c, profile.limits(prof, c, goal[0]["miles"] if goal else None), weeks=min(max(request.args.get("weeks", 12, type=int), 1), 104)))


@app.get("/api/day/<date>")
def day_detail(date):
    """One day in full, for the popup: plan, execution score, and each run with its pace and heart rate series and route outline."""
    try:
        dt.date.fromisoformat(date)
    except ValueError:
        return jsonify(error="Not a date."), 400
    c = db.cfg()
    prof = db.get("profile")
    if not prof:
        return jsonify(error="No data yet."), 404
    goal = db.rows("SELECT miles FROM races WHERE priority='A' AND date>=? ORDER BY date LIMIT 1", (dt.date.today().isoformat(),))
    return jsonify(execution.day(date, c, profile.limits(prof, c, goal[0]["miles"] if goal else None)))


@app.get("/api/explain")
def explain_plan():
    """Every decision behind the plan, with the athlete's own numbers and the evidence for the rule."""
    c, prof, rs, L = jobs.context()
    if not prof or not L:
        return jsonify(sections=[], response=None)
    if not db.get("response"):
        respond.derive(c.get("hrmax") or prof.get("hrmax_observed"))
    return jsonify(sections=explain.build(c, prof, rs, L), response=db.get("response"))


def references():
    """The sources named in PRINCIPLES.md, with the principles that use each: (peer-reviewed, other)."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "PRINCIPLES.md"), encoding="utf-8") as f:
        text = f.read()
    body, _, refs = text.partition("## References")
    rules = re.findall(r"^(\d+)\. (.+?)(?=^\d+\. |^## |\Z)", body, re.S | re.M)
    papers, other = [], []
    for line in refs.splitlines():
        m = re.match(r"- (.+?) \((\d{4})\)\. (.+)", line)
        if not m:
            continue
        name = re.split(r"[ ,]", m.group(1))[0]
        used = [int(n) for n, t in rules if re.search(rf"{re.escape(name)}[^()]*?,? {m.group(2)}|{re.escape(name)}[^)]{{0,80}}{m.group(2)}", t)]
        item = {"text": line[2:].replace("*", ""), "used": used}
        (other if re.search(r"book|manual|Human Kinetics|public-domain|Not peer-reviewed", line, re.I) else papers).append(item)
    return papers, other


@app.get("/api/references")
def references_api():
    papers, other = references()
    return jsonify(papers=papers, other=other)


@app.get("/api/about")
def about():
    """What the app does and how, built from the live settings and rule tables so it never drifts from the code."""
    c, today = db.cfg(), dt.date.today()
    prof = db.get("profile")
    rs = db.rows("SELECT * FROM races ORDER BY date")
    goal = next((r for r in rs if r["priority"] == "A" and r["date"] >= today.isoformat()), None)
    young = youth.limits(c)
    L = profile.limits(prof, c, goal["miles"] if goal else None, goal.get("goal_time") if goal else None) if prof else {}
    D = lambda m: engine.dist(m, c["units"])
    n_act = db.rows("SELECT COUNT(*) n, SUM(detail IS NOT NULL) d FROM activities")[0]
    yn = lambda b: "on" if b else "off"
    ladder = " → ".join(f"{t} min ({n} x {m})" for t, n, m, _ in engine.T_LADDER)
    zones = "; ".join(f"{engine.ZONE_NAME[z]} {lo:.0%}" + (f"–{hi:.0%}" if hi != lo else "") for z, (lo, hi) in assess.ZONES.items())
    sec = [
        ("Data it uses", [
            f"Your whole Garmin activity list, in summary: {n_act['n'] or 0:,} activities stored. Used for best times, highest sustained mileage, maximum heart rate and breaks from running.",
            f"Second-by-second files for runs in the last {c['detail_weeks']} weeks: {n_act['d'] or 0} stored. Used to measure pace, heart rate and time at each intensity.",
            "Resting heart rate, sleep, overnight HRV and weight for the last 9 weeks, then each new day.",
            "Every other record Garmin keeps for each day (sleep stages, stress, Body Battery, breathing, blood oxygen, Training Readiness and Status, VO2max, all-day heart rate, floors, intensity minutes), saved whole and compressed, newest first and back to the start of your watch history. Nothing reads it yet: it is kept so later questions can be answered without asking Garmin again.",
            "Planning looks at the 8 weeks before each Monday.",
        ]),
        ("Your personal limits (from your history)", [
            f"Peak week: {D(L['peak_miles'])}, from {L['peak_why']}. A block counts only if the six weeks after it held up: no two weeks in a row under 35% of it "
            "(rest after a race, a very long run or a holiday is not counted against it), and no time recorded as sick or injured. Your recent average does not raise it." if L else "Not yet calculated.",
            f"Above {D(engine.half(L['proven_miles']))} a week (the most you have held for eight weeks in the last year) the weekly rise is halved, and after a week or more without running "
            "the distance is held level for three weeks." if L else "",
            f"Longest long run: {D(L['long_run_cap_specific'])} in the race-specific phase, {D(L['long_run_cap_base'])} before it." if L else "",
            f"Maximum heart rate {L['hrmax']}: easy under {L['easy_hr_max']}, steady under {L['steady_hr_max']}, threshold cap {L['threshold_hr_cap']}, race-effort band {L['marathon_hr_band'][0]}–{L['marathon_hr_band'][1]}." if L else "",
            f"Race-specific phase: the last {L['specific_weeks']} weeks before the goal race." if L else "",
        ]),
        ("How fitness is measured", [
            "Threshold speed is the best of: your best efforts in the last 8 weeks (20, 30 and 60 minutes; 5K, 10K, 10 miles, half marathon), your races in the last 26 weeks, and your own pace-to-heart-rate line.",
            f"The pace-to-heart-rate line: below threshold, speed rises almost in a straight line with heart rate. The app fits that line to your last 28 days of steady running and reads it at threshold heart rate (about {c['threshold_hr_fraction']:.0%} of your maximum). No figure from any other runner is involved.",
            f"It may rise at most {c['max_weekly_gain']:.1%} and fall at most {c['max_weekly_loss']:.1%} per week, so one odd run cannot swing your paces.",
            f"All training paces are fractions of threshold speed: {zones}.",
            f"Race predictions use the same speed; marathon and half marathon predictions are slowed by up to {c['max_endurance_penalty']:.0%} when long runs, race-pace miles and weekly volume are short of a full build.",
            "Paces follow your fitness, not your goal time. The goal time is only used to show the gap.",
        ]),
        ("Aerobic base: is it working?", [
            "The idea: aerobic fitness shows up as a faster pace at the same heart rate. That is what the app tracks, and what the aerobic test measures. These are coaching conventions applied alongside the app's other rules, not findings from controlled studies.",
            (f"The aerobic test, every {c['aero_test_weeks']} weeks. Short version: a mile warm-up, then one mile at each of {', '.join(str(x) for x in engine.hr_levels(L['hrmax'])['stages'][:4]) if L else ''} bpm without stopping, then 500 m all out, about 6 miles in all. The all-out finish also checks your maximum heart rate. "
             "The long version is five 2400 m stages with 90 seconds rest, about 10 miles; choose it in Settings if you prefer."),
            "What to look for: the same heart rate at a faster pace. Aerobic adaptation is slow, so expect small changes after 3 weeks and clear ones after 6. Testing more often mostly measures noise.",
            "Between tests the app shows your pace at each heart rate month by month from your ordinary runs, so you can see the trend without waiting.",
            "Those paces are grade-adjusted: each stretch of a run is converted to what it was worth on the flat, using the energy cost of running uphill and downhill (Minetti and colleagues, 2002), so hilly road runs count too. Trail runs are left out: rough ground and walking slow them in ways gradient does not explain. Nothing is adjusted for wind or heat.",
            f"Aerobic runs by heart rate: before the race-specific phase, one session a week is run at a fixed heart rate below your threshold (currently {db.get('aero_lthr') or (engine.hr_levels(L['hrmax'])['start_lthr'] if L else '')} bpm), not at a pace. If the heart rate climbs, you slow down. It builds from 5 to 10 miles.",
            "The heart rate moves up 5 only when you have run 10 miles at the current level in one run. Building patiently at each level is the point.",
            "Easy days stay easy: about 50 beats below your maximum. Endurance falls short for two common reasons: too few miles, and easy miles run too fast.",
            f"Race-pace relationship: a well-trained runner slows by about {aerobic.DOUBLING_GOOD} seconds a mile each time the race distance doubles; {aerobic.DOUBLING_LOOSE}+ means aerobic work is the priority. This is a long-standing coaching rule of thumb. The Fitness page shows yours.",
            "A sign the aerobic base is ready for race-specific work: 10 miles at marathon heart rate with no fall in pace.",
            "200s: 200 m at about 5K pace, 200 m easy, without stopping. Fast legs without hard effort; the point is the difference between the fast and easy halves, not the overall time.",
        ]),
        ("Race predictor and VO2max", [
            "Predictions turn one performance into equivalent times at other distances, using published equations for the oxygen cost of running at a speed and the fraction of capacity that can be held for a given time (Daniels and Gilbert, 1979).",
            "The starting point is your threshold speed, treated as the pace you could hold for an hour.",
            f"For the half marathon, marathon and 50K, the prediction has two parts: your speed, and up to {c['max_endurance_penalty']:.0%} added while your long runs, race-pace miles and weekly volume are short of a full build. The predictor shows how much of the time is that endurance gap, and what the time would be at the same speed once it is closed.",
            "50K is the marathon speed faded for distance. It ignores terrain, so treat it as a rough guide.",
            "The VO2max figure on the Fitness page is Garmin's own estimate from your watch, shown for reference. The app does not use it.",
            "Race results are found in your history as runs of a standard race distance within 6% of your best form of that period, entered by hand, or imported from your own race log (a CSV file). Official times from your log replace the watch times for the same race.",
            "Cross-country, trail and paced races are kept with their notes but do not count toward your fitness numbers.",
        ]),
        ("What it has learned about you", learned(c, L)),
        ("Race-day forecast", [
            "The forecast is where you are likely to be on race day, not where you are today. It is recalculated at every sync, so it moves with what you actually do.",
            "It starts from your current fitness and moves toward your proven level: the best you have shown in race results in the last three years, adjusted for distance using your own record.",
            f"How far it gets depends on the training you complete. Each {forecast.TAU:g} weeks of completed training closes about 63% of the remaining gap; the last {forecast.TAPER_WEEKS} weeks are taper and do not count. This rate is a general rule, not learned from you.",
            "It does not assume you do everything. It uses the share of training you have historically delivered: each of your last 104 weeks is compared with the six weeks before it, and missed or cut weeks pull the average down.",
            "As this plan runs, your actual completion (distance run on planned days against distance planned) replaces the historical figure, taking over fully after about 8 weeks of planned days. Do more of the plan and the forecast improves; miss training and it slips.",
            "You can set the completion figure yourself in Settings instead; the card then shows your choice beside what your history and this plan say.",
            "It also shows the time if you complete all of it, and if you complete 20 points less than expected.",
            "It cannot forecast beyond your proven level. If you go past it, your new results raise the level and the forecast follows.",
        ]),
        ("How each week is chosen", [
            "Race week, taper (3 weeks for a marathon, 1 for a half), tune-up race week, recovery after a race, recovery when warning signs appear, return after missed training, down week, or build week, checked in that order.",
            f"Build weeks add {c['weekly_increase']:.0%} to your recent volume up to your cap. Volume is held level in a week where fast running is being reintroduced.",
            f"A down week (75%) follows {c['build_weeks_before_down']} full weeks in a row; from age 50, two, unless you have set this yourself.",
            "After two or more weeks well below your usual level, for any reason, the return lasts about as long as the break (up to four weeks): about half your usual volume, then three quarters, all easy. The break is spotted from your runs.",
            "During a break the fitness estimate fades too: nothing for the first 10 days without a run, then 0.35% a day, up to 12%, so your first paces back match what you can do now.",
            f"Warning signs: resting heart rate up {c['rhr_rise_bpm']}+ on your normal, HRV down {1 - c['hrv_drop_fraction']:.0%}+, sleep under {c['sleep_7night_min_h']} h a night, easy pace per heartbeat down {c['easy_pace_drop_fraction']:.0%}+. {c['flags_to_back_off']} of them make a recovery week.",
            f"Each Monday the week is planned from real data. The {c['weeks_ahead']} weeks after are planned provisionally, each assuming the one before goes to plan, and are redone at every weekly review.",
        ]),
        ("How sessions progress", [
            f"Threshold ladder, one step on from your biggest session of the last 3 weeks: {ladder}.",
            "Marathon goal: midweek marathon-pace block grows one mile at a time (4 to 8); marathon-pace long runs of 8 → 10 → 12 → 14 miles at least 13 days apart in the specific phase; 10K-pace intervals every third week.",
            "Half marathon goal: half-marathon-pace blocks of 3 to 6 miles in the specific phase. 5K and 10K goals: alternating 5K-pace and 10K-pace intervals, plus threshold.",
            "Long run: never more than 10% beyond your longest run of the last 30 days, and, except for ultra goals, no more than about three hours.",
            f"Your week: {c['run_days']} running days, long run on {['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][c['long_day']]}. With 5 or 6 days there are two quality sessions; with 3 or 4 there is one. Days you cannot run are never used. Days you might be able to run never get the long run or a quality session, only an optional easy run.",
            f"Strength reminders: {yn(c['strength'])}.",
        ]),
        ("Steps outside your runs", [
            "Everyday walking is training load the plan does not schedule, so the app tracks it. It takes your daily step count from Garmin and subtracts the steps of your runs.",
            "If the last 7 days average more than one standard deviation above your own normal, that counts as a warning sign for the weekly plan.",
            "Steps are not added to your running miles: walking loads the body differently from running.",
            "Where to see them: each day of your plan up to today shows its steps outside runs (👣, in thousands) and each week's heading the "
            "average for the days that are over. The Fitness page charts the last 4 weeks day by day; its Trend button adds 8 weeks day by day and the last year week by week. "
            "Walks you record as workouts count as walking.",
            "A run with no step count of its own (older records have none) is counted at your usual running cadence, so its steps are not taken for walking.",
            "Does your walking help? Your history is cut into 4-week blocks, and resting heart rate, easy pace at a fixed heart rate and the watch's VO2max in each block are set against the steps you walked outside runs in the 4 weeks before, with running miles, the time of year, slow change over the years and your watch held level. A link is named only when its whole likely range is on one side of zero (Murtagh and colleagues, 2015; Hanson and Jones, 2015; Paluch and colleagues, 2022). It shows association in your own history, not cause.",
        ]),
        ("Freshness and weekly trend on the calendar", [
            "Freshness is one number for how recovered you are this morning. 100 means everything is at your normal or better; it never goes below 35. Each marker is read over the window the research supports.",
            "Sleep is read from last night alone: a single short night does measurably reduce endurance performance the next day (Lopes and colleagues, 2023; Craven and colleagues, 2022). The last three nights together also count, because sleep debt builds.",
            "HRV and resting heart rate are read as 7-day averages against your own normal range over the 60 days before. One night's reading is too noisy to act on; a 7-day average is the established method (Plews and colleagues, 2012 and 2013), and a shift of half your normal spread is the smallest change treated as real.",
            "So a bad night's sleep eases today's session and a normal night clears it, while HRV and resting heart rate only ease a session once they have drifted for several days.",
            "The week's ±% in each week's heading is your pace for your heart rate across all that week's road runs, hills adjusted, against the four weeks before. It is a weekly comparison because a single run swings with wind, heat, route and time of day.",
            "Read them together over weeks: freshness falling while the weekly ±% falls is fatigue showing in the running.",
            "Both are the app's own measures built from your Garmin data, not Garmin's figures, and neither is a medical reading.",
        ]),
        ("History and execution score", [
            "The History tab lists every planned session that has passed, what you ran that day, and an execution score from 0 to 100. Click a session for the run itself: time of day, heart rate, load, pace and heart rate charts, and the route.",
            "The method is taken from the training-load research, not from weights of the app's own. Running is split into three zones at the two thresholds: easy, moderate and hard. Minutes in each are weighted 1, 2 and 3. That is Lucia's TRIMP (Lucia and colleagues, 2003), a published measure of training load: a minute of hard running counts three times a minute of easy running.",
            "The score is how far the session you ran departed from the session planned, zone by zone, in those weighted minutes, as a share of the planned load. Too much counts the same as too little, except that easy running beyond the plan counts half: the best-known finding here (Foster and colleagues, 2001) is that athletes run easy days harder than intended and hard days easier.",
            "So an easy run done too fast loses marks, a session with the reps cut short loses marks, and a session run much harder than set loses marks too.",
            "What is still the app's own judgement: where the zone boundaries sit without a laboratory test (88% and 102% of your threshold speed; 82% and 89% of maximum heart rate for sessions set by heart rate), and one minute of tolerance per zone for GPS noise. The combined score is a direct use of a validated load measure, not itself a validated test.",
            "A missed session scores 0. Scores build up from the day the app started planning for you.",
            "Load, shown on each run, is the same weighted minutes. Garmin's own training effect and load are shown beside it where Garmin provides them.",
            "The route is drawn as an outline from the watch's GPS points. There is no map behind it, because the app loads nothing from outside services.",
        ]),
        ("Fitness, fatigue and form", [
            "Every run has a load: its easy, moderate and hard minutes weighted 1, 2 and 3 (Lucia's TRIMP), the same measure the execution score uses.",
            "Fitness is your average daily load fading over 42 days; fatigue is the same over 7 days; form is fitness minus fatigue. This is Banister's impulse-response model in its usual simplified form. The 42 and 7 are the conventional values, not fitted to you.",
            "Rising fitness with form mildly negative is normal building. Form deeply negative for long means you are digging a hole. Form should rise toward zero or above in a taper.",
            "Runs older than the detail window count all their minutes as easy, so fitness from more than six months ago is slightly understated.",
        ]),
        ("Watch-outs", [
            "A run more than 10% longer than your longest run of the previous 30 days is flagged, whether you ran it or the plan asks for it this week. In a study of 5,200 runners (Frandsen and colleagues, 2025), that single-run jump went with more overuse injuries.",
            "The same study found no link between injury and week-to-week mileage change, so there is no weekly-increase warning.",
        ]),
        ("Aerobic drift", [
            "For each steady run of 70 minutes or more: how much your pace per heartbeat fell from the first half to the second, leaving out the first 10 minutes.",
            "Lower is better and it should fall as endurance builds. Under 5% is a common coaching rule of thumb; it is not a research threshold. Heat, hills and a fast finish all raise it, so judge the trend, not one run.",
            "Sessions, races, trail runs and treadmill runs are left out.",
        ]),
        ("Season outline", [
            "The Plan page shows every week to your goal race: the kind of week, the total and the long run. Each week assumes the one before goes to plan.",
            "Only this week is fixed. The outline is redrawn at every weekly review from what you actually ran.",
        ]),
        ("Fuelling", [
            "Any planned run of 75 minutes or more shows a fuelling outline in its popup: grams of carbohydrate an hour and what that is in gels.",
            "The amounts follow Jeukendrup (2014): about 30 g an hour for runs of 1 to 2 hours, up to 60 g for 2 to 3 hours, and up to 90 g beyond 2.5 hours if your stomach is trained for it. Long runs in a marathon or ultra build step the amount up toward race day.",
            f"A gel is taken as {c['gel_carbs_g']} g of carbohydrate; set your own under Settings. Race day uses {c['race_carbs_g_per_h']} g an hour.",
        ]),
        ("Age grading", [
            "Each road result is shown as a percentage of the world-best standard for your age and sex at that distance, so a race at 30 and a race at 45 can be compared.",
            "The standards are Alan Jones's 2025 road tables, which are public domain. Your sex and date of birth are read from Garmin once and can be changed or removed under Settings.",
            "Where a course's hills are known, the flat-equivalent time is graded. Off-road and paced races are not graded.",
        ]),
        ("The watch's own threshold", [
            "Garmin's estimate of your threshold pace and heart rate is read once a day and shown beside the app's own figure.",
            "While it is no more than six weeks old it counts as one more piece of evidence for your threshold pace, alongside your best efforts, races and heart-rate line. The best evidence wins, and the weekly limits on change still apply.",
        ]),
        ("Treadmill runs", [
            "A watch on a treadmill guesses distance from arm swing, so pace is not trusted. Treadmill runs are scored on heart rate, and are left out of threshold evidence, pace-at-heart-rate trends and aerobic drift. Their time still counts toward load and their distance toward weekly totals.",
            "Track runs recorded in the watch's track mode are treated as normal runs.",
        ]),
        ("Daily message", [
            "For a morning message with the day's session and any easing, set a daily message address under Settings, Advanced (for example a private ntfy topic), save, and press Send a test message.",
        ]),
        ("Missed sessions", [
            "If a session day passes with no run, the session is moved to the first later day that week that keeps an easy or rest day either side of every hard day. It replaces that day's easy run, and the day is marked as moved.",
            "If you ran the session on a different day, the app recognises it (the run matches the session at 65 or more) and moves nothing.",
            "If no day fits, the session is dropped. Squeezing hard days together costs more than the session gains. Keeping hard days apart is standard coaching practice, not a research threshold.",
            "Long runs are not moved: they sit at the end of the week, and the next week is planned from what you actually ran. Days you were sick, injured or on holiday are not counted as missed. A day you dragged yourself is never overwritten.",
        ]),
        ("Race pacing plan", [
            "Add a race's course as a GPX file (Races & status) and the app gives you a split for every mile or kilometre.",
            "The plan is even effort: every stretch costs the same energy, using Minetti's measured cost of running up and down gradients (2002), the curve behind grade-adjusted pace. Uphill splits are slower, downhill faster, and they add up to your target time.",
            "The target is your goal time, or what you could run today if no goal is set; you can type any time.",
            "The GPX file is read in your browser; only distance and elevation every 100 m are stored. Elevation is smoothed over 300 m because GPX elevation is noisy.",
            "It does not model fatigue, walking, footing, wind or heat. For an ultra, treat it as how the effort should be spread, not as times to hit.",
        ]),
        ("Climb targets", [
            "When your goal race is hilly (about 10 m of climb per km or more), the Plan page shows a climb target for the week and for the long run.",
            "The target ramps from your own climb per mile over the last four weeks to the race's climb per mile, starting 16 weeks out and reaching it 3 weeks out. That is specificity, a coaching principle, not a research finding.",
            "A race's climb comes from its GPX course, or you can enter the total by hand. Climb done is Garmin's figure for each run.",
        ]),
        ("Maps", [
            "Each run's route is drawn as an outline by default, and nothing is loaded from outside.",
            "If you switch on real maps (Settings, Connections), map images are loaded from OpenStreetMap when you open a run. OpenStreetMap's servers then see which area you are looking at. No account, name or run data is sent.",
        ]),
        ("Wind and weather warnings", [
            "With the weather switched on, wind slows today's fast running. Air resistance is about 7.5 to 8% of the energy cost of running at 21.5 km/h in still air, and the cost of running into a wind rises with the square of its speed (Pugh, 1971). A tailwind gives back less than a headwind costs (Davies, 1980), so on a loop route a wind always costs time. These figures are as published summaries report them; the papers themselves could not be retrieved to check them.",
            f"The allowance is a model built on that figure: the route runs against the wind for half the way and with it for the other half, at the same effort throughout, and the extra time is the allowance. The forecast wind is for 10 m up, so it is scaled to {heat.RUN_HEIGHT:.0%} of its speed at running height. It comes to about 2% at a forecast 20 km/h, 4.5% at 30 km/h and 7% at 40 km/h, up to {heat.MAX_WIND_PCT:g}%. The running cost, the scaling and the loop-route assumption are the app's own choices, so this is a modelled allowance, not a measurement. Race results cannot show it, because a race averages its headwind and tailwind legs.",
            "It is added to the heat allowance for fast running only; easy running is not paced. The best start hour counts wind and heat together.",
            f"Thunder, freezing rain, heavy snow, or a wind of {heat.GALE_KMH:g} km/h (gusts {heat.GUST_KMH:g} km/h) or more at your start hour, turn the run into an easy one with advice to use a treadmill. Those wind levels are where Met Éireann's yellow wind warning starts. The thunder rule follows athletic trainers' guidance to go indoors when lightning is near; these are safety rules, not findings from a trial.",
            "In Ireland the app also reads Met Éireann's public warnings feed (www.met.ie/warningsxml/rss.xml). It finds your county from where your latest GPS run started (rounded to a tenth of a degree) and from nowhere else, and shows the warnings for your county, its province or all of Ireland, exactly as issued, for today and the next two days.",
            "An Orange (Severe) or Red (Extreme) warning for wind, snow or ice, thunderstorm, fog, heat, low temperature, rain or flood that covers your start hour turns today's run into an easy one; for Red the advice is not to run outdoors. A Yellow warning is shown and changes nothing. Coastal and sea warnings are not used. Which warnings matter, and these levels, are the app's own judgement, in line with Met Éireann's own advice at each level.",
            "Licence: Copyright Met Éireann. Source: www.met.ie. Published under Creative Commons Attribution 4.0 International (https://creativecommons.org/licenses/by/4.0/), with Met Éireann's added rules that warnings are shown without material change, kept up to date and removed when they expire. Met Éireann does not accept any liability whatsoever for any error or omission in the data, their availability, or for any loss or damage arising from their use. The wording, times, area and level of each warning are unchanged; only its formatting is simplified. If the feed cannot be read for three hours, no warning is shown and the page says so.",
        ]),
        ("Pain and feel, after a run", [
            "After a run the Plan page offers two optional taps: how it felt (easy, fine, hard, wrecked) and whether anything hurt (foot or Achilles, calf or shin, knee, hip or glute, hamstring, back, or nothing). Nothing is needed from you; the plan is the same without them.",
            "Wrecked counts as one recovery sign, as a very hard effort rated on your watch does. The other feel ratings change nothing.",
            "One pain report counts as one recovery sign for two days. Pain on two different days in a week holds the sessions at easy running, and shortens the long run, until three days after the last report. Pain at the same place on three days in two weeks adds a note to have it looked at. Mild pain that settles by the next morning is the usual line for running on, in the Achilles trial this rests on (Silbernagel and colleagues, 2007); the two-day rule is this project's own.",
            "It is not a diagnosis and cannot tell a niggle from an injury. Sharp pain, pain at night, or a change in how you run is a reason to stop and be seen.",
        ]),
        ("Daily adjustment", [
            f"Status: {yn(c['daily_adjust'])}. Runs at {c['run_time']}. A bad night's sleep eases today's session; HRV and resting heart rate ease it only when their 7-day average has drifted.",
            "Sleep points, against your own normal: last night an hour or more under = 1 (two hours under, or under 5 hours = 2); last night's sleep score below your normal range = 1 (far below = 2); the last 3 nights averaging an hour under = 1. Sleep counts for at most 2.",
            "Trend points: 7-day HRV half a spread below your normal = 1 (a full spread below, outside your normal range = 2); 7-day resting heart rate 3 above normal = 1 (5 above = 2).",
            "The windows come from the research. The exact point values are the app's own choice.",
            f"Each point eases today's fast running by {calibrate.value('slow_per_point'):.1%}, up to four points. Easy running is not changed.",
            f"How strongly it responds is set by the Daily adjustment slider in Settings (now {c['readiness_response']}%). At 100% the easing above applies in full, and 3+ points, or a point or more on three mornings running, turn the session into an easy run of the same distance, on the watch too. Lower settings ease paces proportionally less and need more points (4 at 75%, 5 at 50%, 6 at 25%); the three-mornings rule applies at 75% and above. At 50% (the default), which also covers the two weeks after an illness (where it takes 3 points instead of 1), a poor night's sleep eases paces but does not replace the session. At 0% sessions are never changed. An easy-run change shows the planned session and comes back once you have recovered.",
            "Every scheduled contact with Garmin (the daily sync, which is moved up to 30 minutes either way, and the hourly syncs after it, each at its own random time past the hour) is moved by its own random amount, so installs do not all reach Garmin at the same moment.",
            "The easing per point is measured from your own runs once there are enough; see What it has learned about you.",
        ]),
        ("Holidays", [
            "Add a holiday with its dates and choose how you want to run: " + "; ".join(v.lower() for v in engine.HOLIDAY_MODES.values()) + ".",
            "Sessions only keeps the quality sessions and drops everything else. Easy runs only turns sessions and the long run into shorter easy runs.",
            "Strength reminders are dropped while you are away. A race during a holiday is left as planned.",
            "There is no return period after a holiday. If your running dropped a lot, the next weekly review treats it as a return week automatically.",
        ]),
        ("Work trips and jet lag", [
            "Add a work trip with its dates. Every run in that time becomes a short easy run (up to 5 miles) marked optional, and strength reminders are dropped. Rest days stay rest days.",
            "Skipped runs on a trip are not counted as missed and do not affect the next weekly review. A race during a trip is left as planned.",
            "There is no return period afterwards. A night or two of short sleep lowers endurance the next day (Lopes et al. 2023; Craven et al. 2022), which is why the runs are easy and optional, not dropped from the plan altogether.",
        ]),
        ("Too busy to run", [
            "Use this on days work leaves no time to run: tap Too busy today on Today's card, or add dates on the Races page. Those days become rest.",
            "The week is rebuilt around them: the long run moves to a day you are free, and a quality session moves to the nearest easy day that has no hard day beside it. If there is no such day the session is dropped for that week, not squeezed in.",
            "The runs you miss are not made up later, and they are not counted as missed in the weekly review. There is no return period.",
        ]),
        ("Sick or injured", [
            "While marked sick or injured, every day is rest.",
            "After sickness: easy running only for as many days as you were out plus two (at least 3, up to 10), building from half distance. Entries that touch, such as two days written as two entries, count as one illness.",
            "After injury: easy running only for twice the days you were out (up to 14).",
            "Any change replans from today.",
        ]),
        ("Recovering", [
            "Use this while you are running but not yet well, for example on antibiotics. Sessions become easy running and the long run is shortened to about 60% (up to 8 miles). Nothing is rested.",
            "Choose the second option if the antibiotic can affect tendons (the fluoroquinolones, such as ciprofloxacin or levofloxacin): it adds a reminder to keep it flat and slow.",
            "You do not have to set this to be looked after. For two weeks after any sickness you record, a poor recovery sign on the morning of a long run or a session (a short night, a heart rate or HRV off your normal, or a resting heart rate 4 or more above it) eases that day by itself and says why.",
        ]),
        ("Your watch", [
            f"Status: {yn(c['push_enabled'])}. The next {c['push_days']} days are kept on your Garmin calendar as structured workouts with pace targets on the fast parts" + (", judged on your average pace for the lap, not your pace at that instant." if push.lap_pace() else "."),
            f"Easy and steady runs: {'pace range alerts' if c['easy_target'] == 'pace' else 'heart rate alerts' if c['easy_target'] == 'hr' else 'no pace alerts'}.",
            f"Naming finished runs: {'not used under 18' if youth.limits(c) else yn(c['name_runs'])}. A run that followed one of this app's workouts is named after its session on Garmin, and its notes say what it was for, the target and your repeats. A name or note you wrote is never changed. Anyone who can see the run can read them; nothing about sleep or health is included.",
            "A day is re-sent only when it changes: a replan, a move, or today's pace adjustment. Only workouts made by this app (names starting PZ) are ever deleted.",
            "Every hour, at a random time past the hour, the app syncs again: it reads new runs, updates the plan, and puts back any workout missing from your Garmin calendar, such as one deleted in Garmin Connect.",
        ]),
        ("Moving sessions", [
            "Drag any future day onto another to swap them. It warns if two hard days end up back to back.",
            "Your moves are kept when the plan is recalculated: they are replayed onto the new plan. Undo reverses the last move.",
        ]),
        ("Keeping itself running", [
            "Checks every 5 minutes whether today's sync has happened; catches up after the computer was off; retries failed Garmin requests with growing waits.",
            f"Requests to Garmin are spaced {c['pause_min_s']:g}–{c['pause_max_s']:g} seconds apart at random. Everything downloaded is cached.",
            "The plan page warns when there has been no successful sync for 7 days.",
        ]),
        ("Fuelling", [
            "Marathon and longer: practise taking carbohydrate on long runs, building from 30 g an hour early in the plan to 60–70 g an hour in the last ten weeks. The long run note shows the week's target.",
            f"Race day for a half marathon or longer: {c['race_carbs_g_per_h']} g of carbohydrate an hour as a minimum, in small amounts every 15–20 minutes, with whatever you practised.",
            "Marathon: 10–12 g of carbohydrate per kg of body weight per day for the last 36–48 hours.",
            "You are still growing: eat enough for growth and for the running, and do not try to lose weight for running. Missed or irregular periods, constant tiredness or repeated injuries are reasons to see a doctor." if young else
            "Do not train hard while eating well under what you burn. If you want to lose weight, do it early in the plan, by a small daily deficit, and stop before the race-specific phase.",
            "No caffeine or energy drinks before running or racing: they have no place in a teenager's diet (American Academy of Pediatrics, 2011)." if young else None,
        ]),
        ("Under 18", [
            youth.reason(young, c["units"]),
            f"Also: an easier week every third week, no all-out tests, at most {youth.THRESHOLD_MIN} minutes at threshold in a session, and a sleep warning when seven nights average under {youth.SLEEP_MIN_H:g} hours.",
            "They come from your date of birth, no setting goes past them, and they ease at each birthday until 18.",
        ] if young else []),
        ("Strength", [
            "Learn each exercise with someone who can check your form, using body weight before adding any load." if young else None,
            "Two short sessions a week on the days shown (the day after the long run, and after the run on the midweek session day, so neither is the day before fast running), one a week in the last ten weeks, none in the last two weeks before the goal race.",
            "Strength A: squat or leg press; single-leg deadlift; calf raises with straight and bent knee; side plank.",
            "Strength B: split squat or step-up; hip thrust; hamstring curl or bridge walk-outs; then plyometrics: pogo hops, skipping for height and bounding, quick and light, with full recovery between sets.",
            "Three sets of 5–8 controlled reps, stopping well short of failure. Start light for four weeks, then add load.",
        ]),
        ("Backups and calendars", [
            f"Automatic backups: {yn(c['auto_backup'])}. One is made every night on this computer and thinned as it ages: every day for the last {backup.DAILY} days, the last of each of the last {backup.WEEKLY} weeks, and the last of each of the last {backup.MONTHLY} months. Older ones are deleted. This is the standard grandfather-father-son scheme.",
            "Restore options: everything; settings and races only; or the plan only. Restoring everything keeps this computer's own Garmin connection. The state just before any restore is saved first, so it can be undone.",
            "Download backup gives a copy with every login secret removed, for keeping somewhere else. To keep a copy off this computer every day, tools/pull_backup.py fetches one from another computer into a folder that a sync app such as Google Drive for desktop or iCloud Drive uploads.",
            "Calendar file: the next sessions as a file that Apple Calendar, Outlook or Google Calendar can import.",
        ]),
        ("Privacy and security", [
            "No password is stored, anywhere. Your Garmin password goes straight to Garmin once and is exchanged for an access token. Garmin offers personal apps no sign-in that avoids this.",
            "The Garmin tokens and your notification address are encrypted before they are stored. The key is kept in a separate file outside the data folder, readable only by you, so a copy of your data or a backup gives away no logins.",
            "What encryption here cannot do: someone who can read all of your user account's files can read the key as well. Full-disk encryption on the computer is the protection against that.",
            "Nothing is sent anywhere except your watch's service (Garmin, or COROS if you choose it), your notification address if you set one, only if you switch heat adjustment on, your rough location (to about 10 km) to Open-Meteo for the weather, and, unless you switch it off, a daily request to GitHub for the latest version number.",
            "From other devices the app needs a password, set on this computer; only a salted hash of it is kept. Five wrong attempts lock that device out for 15 minutes. The app refuses to listen on the network without one.",
            "On a Raspberry Pi the installer creates a certificate so the connection is encrypted (https). Your browser will warn once because the certificate is self-made.",
            "Every change must come from the app's own page: requests from other websites, unknown host names and forged forms are refused. The page runs no script except its own file.",
            "Logs are private to you and are filtered for anything resembling a password, token, key or email address.",
            "The app is checked with a red-team test suite organised by the OWASP Top 10, two static security scanners, a known-vulnerability audit of its libraries, and two secret scanners (gitleaks and trufflehog).",
        ]),
    ]
    return jsonify(sections=[{"title": t, "items": [i for i in items if i]} for t, items in sec if items])


@app.get("/api/logs")
def logs():
    try:
        with open(os.path.join(db.HOME, "logs", "periodize.log")) as f:
            return jsonify(lines=f.readlines()[-200:])
    except OSError:
        return jsonify(lines=[])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=os.environ.get("PERIODIZE_HOST", "127.0.0.1"), help="use 0.0.0.0 to reach the app from other devices")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PERIODIZE_PORT", "8321")))
    ap.add_argument("--set-password", action="store_true", help="choose the app password needed from other devices, then exit")
    ap.add_argument("--allow-host", help="add a hostname that may be used to reach the app, then exit")
    ap.add_argument("--always-login", choices=("on", "off"), help="require the app password even from this computer (use behind a reverse proxy), then exit")
    a = ap.parse_args()
    if not (a.set_password or a.allow_host or a.always_login):
        updates.launch(sys.argv[1:])           # run the version chosen in the app, if one was
    if a.set_password:
        return set_password()
    if a.always_login:
        if a.always_login == "on" and not db.get("app_password"):
            sys.exit("Set a password first: python web.py --set-password")
        db.put("always_login", a.always_login == "on")
        return print("Password required from this computer too:", a.always_login)
    if a.allow_host:
        db.put("allowed_hosts", sorted(set((db.get("allowed_hosts") or []) + [a.allow_host.lower()])))
        return print("Allowed:", a.allow_host)
    setup(db.HOME)
    lock = open(os.path.join(db.HOME, "app.lock"), "w")  # noqa: SIM115 - held open for the life of the process
    try:
        _lock_file(lock)                                     # one copy only, or workouts would be sent twice
    except OSError:
        sys.exit("Periodize My Run is already running.")
    if a.host not in ("127.0.0.1", "localhost", "::1") and not db.get("app_password") and not _no_password():
        sys.exit("Refusing to listen on the network without an app password. Run: python web.py --set-password")
    key = vault.get("secret_key")          # the key that signs login cookies is kept encrypted, like the other secrets
    if not key:
        key = db.get("secret_key") or secrets.token_hex(32)
        vault.put("secret_key", key)
        db.put("secret_key", None)
    app.secret_key = key
    cert, pkey = os.path.join(db.HOME, "tls", "cert.pem"), os.path.join(db.HOME, "tls", "key.pem")
    tls = os.path.exists(cert) and os.path.exists(pkey)
    app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=tls,
                      PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME, MAX_CONTENT_LENGTH=512 * 1024)
    app.config["SESSION_COOKIE_NAME"] = cookie_name(a.port)
    threading.Thread(target=jobs.scheduler, daemon=True).start()
    jobs.resume_pending()
    from cheroot.wsgi import Server
    server = Server((a.host, a.port), app, numthreads=8, server_name="periodize-my-run")
    if tls:
        import ssl

        from cheroot.ssl.builtin import BuiltinSSLAdapter
        server.ssl_adapter = BuiltinSSLAdapter(cert, pkey)
        server.ssl_adapter.context.minimum_version = ssl.TLSVersion.TLSv1_2
        server.ssl_adapter.context.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")   # TLS 1.2 with forward secrecy and AEAD only: no CBC (LUCKY13)
    log.info("Periodize My Run started on %s://%s:%d", "https" if tls else "http", a.host, a.port)
    try:
        server.start()
    except KeyboardInterrupt:
        server.stop()


if __name__ == "__main__":
    main()
