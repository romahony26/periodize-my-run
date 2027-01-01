"""Limits for a runner under 18, worked out from the date of birth. Nothing to switch on, and no setting goes past them.

The research supports the direction, not the numbers: distances by age are opinion, not evidence (Krabak and colleagues, 2021). More
hours a week of organised sport went with more injuries in young athletes (Jayanthi and colleagues, 2015), too much load for the
recovery harms them in ways that reach beyond the injury itself (Brenner and Watson, 2024), and short sleep went with injury in
adolescents (Milewski and colleagues, 2014). So the figures below are this project's own, set on the cautious side. [P]
"""
import datetime as dt

ADULT = 18
# age: (most miles a week, longest run, longest race). Anyone younger than the first row gets the first row.
BY_AGE = {12: (10, 4, 3.2), 13: (15, 5, 6.3), 14: (20, 6, 6.3), 15: (25, 8, 6.3), 16: (30, 9, 13.2), 17: (35, 11, 13.2)}
RUN_DAYS = 5               # two days a week with no running
WEEKLY_INCREASE = 0.10
BUILD_WEEKS = 2            # an easier week every third week
THRESHOLD_MIN = 20         # the most minutes at threshold in one session
MIN_RUN = 2                # miles in the shortest run worth going out for
SESSION_SHARE = 0.40       # the most of a week one harder session may be, warm-up included
SLEEP_MIN_H = 7.5          # a 7-night average under this is a warning sign (an adult's is 6)


def age(c, day=None):
    try:
        b = dt.date.fromisoformat(str(c.get("birth_date"))[:10])
    except ValueError:
        return None
    day = day or dt.date.today()
    return day.year - b.year - ((day.month, day.day) < (b.month, b.day))


def limits(c, day=None):
    """{"age", "miles", "long", "race"} for a runner under 18, or None for an adult or an unknown age."""
    a = age(c, day)
    if a is None or a >= ADULT:
        return None
    miles, long_run, race = BY_AGE[max(a, min(BY_AGE))]
    return {"age": a, "miles": miles, "long": long_run, "race": race, "run_days": RUN_DAYS}


def apply(c, day=None):
    """The settings with the limits laid over them. The stored settings are left alone, so they return at 18. Changes nothing for an adult."""
    y = limits(c, day)
    if not y:
        return c
    c = dict(c)
    blocked = list(c.get("blocked_days") or [])
    c.update({
        "run_days": min(int(c.get("run_days") or RUN_DAYS), RUN_DAYS),
        "peak_miles_override": min(c["peak_miles_override"], y["miles"]) if c.get("peak_miles_override") else None,
        "weekly_increase": min(c.get("weekly_increase") or 0, WEEKLY_INCREASE), "volume_boost": 0.0, "easy_run_miles": None,
        "build_weeks_before_down": min(c.get("build_weeks_before_down") or BUILD_WEEKS, BUILD_WEEKS),
        "min_easy_run_miles": min(c.get("min_easy_run_miles") or MIN_RUN, MIN_RUN),      # more short runs, not fewer long ones
        "aero_test": False, "aero_runs": False,                      # the test ends with 500 m all out
        "sleep_7night_min_h": max(c.get("sleep_7night_min_h") or 0, SLEEP_MIN_H),
        # an optional run on a "maybe" day would take a rest day, so such a day simply carries no run
        "blocked_days": blocked + [d for d in c.get("maybe_days") or [] if d not in blocked], "maybe_days": []})
    return c


def fit_session(day, target, y):
    """A harder session (label, steps, miles) sized to the week: a shorter warm-up and cool-down first, and if it is still too much of the
    week, an easy run with strides in its place."""
    label, steps, miles = day
    most = min(max(SESSION_SHARE * target, 4), y["long"])
    if miles <= most:
        return day
    if len(steps) == 3 and steps[0] == ("d", 2, "easy") and steps[2] == ("d", 2, "easy") and miles - 2 <= most:
        return label, [("d", 1, "easy"), steps[1], ("d", 1, "easy")], miles - 2
    m = max(int(min(0.3 * target, y["long"]) * 2) / 2, MIN_RUN)
    return "Easy + strides", [("d", m, "easy"), ("strides", 6)], m


def reason(y, units="mi"):
    d = (lambda m: f"{m * 1.609344:.0f} km") if units == "km" else (lambda m: f"{m} miles")
    return (f"Limits for age {y['age']}: at most {d(y['miles'])} a week, a longest run of {d(y['long'])}, {y['run_days']} running days and one harder session a week. "
            "Club and school runs count toward these. Mark club days in Settings and the week's hard session goes on one of them: club's session or the plan's, never both. [P]")
