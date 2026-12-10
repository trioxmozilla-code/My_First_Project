"""Numbers for the Monitoring page: sign-in times, decisions and time taken per executive.

Pure functions (no Streamlit) so they are easy to test.
"""

from datetime import datetime, timedelta

from components.db import STAMP

DECISION_FORMAT = "%d-%m-%Y %I:%M %p"
ONLINE_WITHIN_MINUTES = 5
LONGEST_COUNTED_HOURS = 12      # a case left open longer than this is not counted in the average


def _when(text, fmt):
    try:
        return datetime.strptime(text, fmt)
    except (TypeError, ValueError):
        return None


def minutes_text(minutes):
    if minutes is None:
        return "-"

    minutes = int(round(minutes))

    if minutes < 60:
        return f"{minutes} min"

    return f"{minutes // 60} h {minutes % 60:02d} min"


def clock(moment):
    return moment.strftime("%I:%M %p") if moment else "-"


def session_state(session, now):
    """Online / Signed out / Timed out for one session row."""
    if session["logout_at"]:
        return "Signed out"

    seen = _when(session["last_seen"], STAMP)

    if seen and (now - seen) <= timedelta(minutes=ONLINE_WITHIN_MINUTES):
        return "Online"

    return "Timed out"


def build(day, people, sessions, opens, decisions, pending=None, now=None):
    """Everything for one date.

    people     names of the executives to list
    sessions   db.get_sessions()
    opens      db.get_case_opens()
    decisions  db.get_decision_log()
    pending    {name: cases still assigned and open}
    """
    now = now or datetime.now()
    pending = pending or {}

    rows = {name: {
        "Executive": name, "first_login": None, "last_out": "-", "online_min": 0.0,
        "State": "Not signed in", "opened": set(), "Approved": 0, "Hold": 0, "Rejected": 0,
        "times": [], "Pending now": pending.get(name, 0),
    } for name in people}

    log = []
    session_rows = []

    for item in sessions:
        login = _when(item["login_at"], STAMP)

        if not login or login.date() != day:
            continue

        name = item["name"] or item["username"]
        row = rows.setdefault(name, {
            "Executive": name, "first_login": None, "last_out": "-", "online_min": 0.0,
            "State": "Not signed in", "opened": set(), "Approved": 0, "Hold": 0, "Rejected": 0,
            "times": [], "Pending now": pending.get(name, 0),
        })
        seen = _when(item["last_seen"], STAMP) or login
        state = session_state(item, now)
        ended = _when(item["logout_at"], STAMP) if item["logout_at"] else seen

        row["first_login"] = min(row["first_login"], login) if row["first_login"] else login
        row["online_min"] += max((ended - login).total_seconds() / 60, 0)
        row["State"] = state
        row["last_out"] = clock(ended) if state != "Online" else "Online now"

        session_rows.append({
            "Executive": name, "Login": clock(login),
            "Logout / last active": clock(ended) if state != "Online" else "Online now",
            "Duration": minutes_text((ended - login).total_seconds() / 60),
            "How it ended": state,
        })

    opened_by = {}

    for item in opens:
        moment = _when(item["at"], STAMP)

        if moment:
            opened_by.setdefault((item["case_key"], item["name"]), []).append(moment)

            if moment.date() == day and item["name"] in rows:
                rows[item["name"]]["opened"].add(item["case_key"])

    for item in decisions:
        moment = _when(item["at"], DECISION_FORMAT)

        if not moment or moment.date() != day:
            continue

        name = item["by_user"]
        row = rows.setdefault(name, {
            "Executive": name, "first_login": None, "last_out": "-", "online_min": 0.0,
            "State": "Not signed in", "opened": set(), "Approved": 0, "Hold": 0, "Rejected": 0,
            "times": [], "Pending now": pending.get(name, 0),
        })
        row[item["status"]] += 1

        starts = [m for m in opened_by.get((item["case_key"], name), []) if m <= moment + timedelta(minutes=1)]
        taken = None

        if starts:
            taken = max((moment - max(starts)).total_seconds() / 60, 0)

            if taken <= LONGEST_COUNTED_HOURS * 60:
                row["times"].append(taken)
            else:
                taken = None

        log.append({
            "Time": clock(moment), "Vehicle": item["case_key"].split("::")[-1], "Executive": name,
            "Decision": item["status"], "Time taken": minutes_text(taken),
        })

    table = []

    for row in sorted(rows.values(), key=lambda r: r["Executive"].casefold()):
        average = sum(row["times"]) / len(row["times"]) if row["times"] else None
        decided = row["Approved"] + row["Hold"] + row["Rejected"]
        table.append({
            "Executive": row["Executive"],
            "Status": row["State"],
            "First login": clock(row["first_login"]),
            "Logout / last active": row["last_out"],
            "Time online": minutes_text(row["online_min"]) if row["first_login"] else "-",
            "Cases opened": len(row["opened"]),
            "Approved": row["Approved"],
            "Hold": row["Hold"],
            "Rejected": row["Rejected"],
            "Total decided": decided,
            "Avg time per QC": minutes_text(average),
            "Pending now": row["Pending now"],
            "_avg": average,
        })

    return {"table": table, "sessions": session_rows, "decisions": log}


# =========================================================
# QC TAT: what each executive's decisions stand at, per day
# =========================================================

def standing_decisions(decisions):
    """The decision that stands for each case: its latest Hold / Approved / Rejected.

    A case approved and later put on Hold counts only once, as Hold (so Approved
    goes down by one and Hold goes up by one). Each item gets its moment and the
    time it took (open to decision) when that is known.
    """
    latest = {}

    for item in decisions:                      # the log is in the order the decisions were made
        latest[item["case_key"]] = item

    return latest


def tat(day, people, opens, decisions, end=None):
    """{"table": one row per executive, "cases": the standing decisions made from `day` to `end` (default one day)}."""
    end = end or day
    opened_by = {}

    for item in opens:
        moment = _when(item["at"], STAMP)

        if moment:
            opened_by.setdefault((item["case_key"], item["name"]), []).append(moment)

    rows = {name: {"Executive": name, "Approved": 0, "Hold": 0, "Rejected": 0, "times": []} for name in people}
    cases = []

    for case_key, item in standing_decisions(decisions).items():
        moment = _when(item["at"], DECISION_FORMAT)

        if not moment or not (day <= moment.date() <= end):
            continue

        name = item["by_user"]
        row = rows.setdefault(name, {"Executive": name, "Approved": 0, "Hold": 0, "Rejected": 0, "times": []})
        row[item["status"]] += 1

        starts = [m for m in opened_by.get((case_key, name), []) if m <= moment + timedelta(minutes=1)]
        taken = None

        if starts:
            taken = max((moment - max(starts)).total_seconds() / 60, 0)

            if taken > LONGEST_COUNTED_HOURS * 60:
                taken = None
            else:
                row["times"].append(taken)

        cases.append({
            "Date": moment.strftime("%d-%m-%Y"), "Time": clock(moment), "_at": moment,
            "Vehicle": case_key.split("::")[-1], "Executive": name,
            "Decision": item["status"], "TAT": minutes_text(taken),
        })

    table = []

    for row in sorted(rows.values(), key=lambda r: r["Executive"].casefold()):
        average = sum(row["times"]) / len(row["times"]) if row["times"] else None
        table.append({
            "Executive": row["Executive"],
            "Approved": row["Approved"], "Hold": row["Hold"], "Rejected": row["Rejected"],
            "Total": row["Approved"] + row["Hold"] + row["Rejected"],
            "Avg TAT": minutes_text(average), "_avg": average,
        })

    cases.sort(key=lambda c: c["_at"])

    return {"table": table, "cases": cases}


def daily_counts(days, name, decisions):
    """Counts per date for the given days; `name` None = everyone."""
    counts = {day: {"Date": day.strftime("%d-%m-%Y"), "Approved": 0, "Hold": 0, "Rejected": 0} for day in days}

    for item in standing_decisions(decisions).values():
        moment = _when(item["at"], DECISION_FORMAT)

        if moment and moment.date() in counts and (name is None or item["by_user"] == name):
            counts[moment.date()][item["status"]] += 1

    return list(counts.values())