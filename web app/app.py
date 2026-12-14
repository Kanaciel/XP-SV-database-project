
import csv
import io
import os
import pathlib
import re
import secrets
import sqlite3
import datetime
import threading
import time
from flask import (Flask, render_template, jsonify, request, abort,
                   session, redirect, url_for, g, Response)

import accounts

app = Flask(__name__)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


# ---- Report database (written by the scanner, only READ here) -------------
# Which file to read, first match wins:
#   1. environment variable TEST_REPORTS_DB
#   2. the first line of db_path.txt next to this file (lines starting with # are skipped)
#   3. test_reports.db next to this file (the old behaviour)
# A relative path is relative to this folder, e.g. ..\scanner_stable\test_reports.db
def find_db_path():
    path = os.environ.get("TEST_REPORTS_DB", "").strip().strip("\"'")
    path_file = os.path.join(BASE_DIR, "db_path.txt")
    if not path and os.path.exists(path_file):
        with open(path_file, encoding="utf-8-sig") as f:
            lines = [ln.strip().strip("\"'") for ln in f]
        path = next((ln for ln in lines if ln and not ln.startswith("#")), "")
    if not path:
        return os.path.join(BASE_DIR, "test_reports.db")
    path = os.path.expandvars(os.path.expanduser(path))
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(BASE_DIR, path))


DB_PATH = find_db_path()
# file:///D:/... form, so spaces and # in folder names cannot break the read-only URI
DB_URI = pathlib.Path(DB_PATH).as_uri() + "?mode=ro"
# Columns this app needs (filters + default table columns). Others are optional.
NEEDED_COLUMNS = {"id", "full_serial_number", "result", "file_path",
                  "po_number", "part_number", "serial_number"}


def check_reports_db():
    """Print a clear warning at start-up instead of an error on the first page load."""
    print(f"Reading reports from: {DB_PATH}")
    if not os.path.exists(DB_PATH):
        print("  WARNING: that file does not exist yet. Start the scanner once, or fix the path.")
        return
    try:
        con = sqlite3.connect(DB_URI, uri=True, timeout=10)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(test_reports)")}
        finally:
            con.close()
    except sqlite3.Error as e:
        print(f"  WARNING: cannot read it: {e}")
        return
    missing = NEEDED_COLUMNS - cols
    if missing:
        print(f"  WARNING: test_reports is missing column(s): {', '.join(sorted(missing))}")

API_TOKEN = os.environ.get("KO_PHAI_TEST_THI_CUT", "123")
PAGE_SIZE = 50
DEFAULT_DAYS = 7      # first visit: reports of the last 7 days (today included)

# ---- Login (master accounts) ----------------------------------------------
# The key that signs the login cookie. It is created once and saved in
# secret_key.txt so logins survive a restart. Keep that file private.
SECRET_KEY_PATH = os.path.join(BASE_DIR, "secret_key.txt")


def load_secret_key():
    env = os.environ.get("TEST_REPORTS_SECRET")
    if env:
        return env
    if os.path.exists(SECRET_KEY_PATH):
        with open(SECRET_KEY_PATH, encoding="utf-8") as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(SECRET_KEY_PATH, "w", encoding="utf-8") as f:
        f.write(key)
    return key


app.secret_key = load_secret_key()
app.config.update(
    SESSION_COOKIE_NAME="test_reports_session",   # own name: cookies are shared between ports
    SESSION_COOKIE_HTTPONLY=True,                 # JavaScript cannot read the cookie
    SESSION_COOKIE_SAMESITE="Lax",                # not sent with requests from other websites
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=8),
)

accounts.init_accounts_db()

# Slow down password guessing: max 5 wrong attempts per PC in 5 minutes
MAX_FAILS, FAIL_WINDOW = 5, 300
_fails = {}
_fails_lock = threading.Lock()


def recent_fails(ip):
    now = time.time()
    with _fails_lock:
        _fails[ip] = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
        return len(_fails[ip])


def add_fail(ip):
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())


def clear_fails(ip):
    with _fails_lock:
        _fails.pop(ip, None)


def current_master():
    """The logged-in master account (dict) or None. Re-checked against accounts.db
    on every request, so a disabled or deleted account loses access immediately."""
    if not hasattr(g, "master"):
        g.master = None
        uid = session.get("uid")
        if uid:
            g.master = accounts.get_active_account(uid)
            if g.master is None:
                session.clear()
    return g.master


@app.context_processor
def inject_master():
    return {"master": current_master()}


# View modes shown as buttons above the filters: (key, label).
# To add a new mode later: add it here, then add a matching block in index.html.
MODES = [
    ("table", "Table"),
    ("graph", "Graph"),
    ("shift", "Time & Shift"),
]
DEFAULT_MODE = "table"

# Columns shown in the table when the page is first opened (all others are hidden
# until ticked). Names must match the database column names.
DEFAULT_COLUMNS = ["id", "full_serial_number", "result", "ate_check", "note", "file_path"]

# Filters shown on the page: column name -> "like" (contains) or "exact"
FILTERS = {
    "po_number": "like",
    "part_number": "like",
    "serial_number": "like",
    "result": "exact",
}


# ---- ATE check (verified ticks) ------------------------------------------
# Stored in its OWN small database file, so test_reports.db is never modified
# and the ticks survive if you replace test_reports.db with a newer copy.
ATE_DB_PATH = os.path.join(BASE_DIR, "ate_checks.db")
ATE_COLUMN = "ate_check"      # virtual column, not part of test_reports


def init_ate_db():
    con = sqlite3.connect(ATE_DB_PATH, timeout=10)
    try:
        with con:
            con.execute("""CREATE TABLE IF NOT EXISTS ate_checks (
                               report_id  INTEGER PRIMARY KEY,
                               checked_at TEXT NOT NULL,
                               checked_ip TEXT)""")
            cols = [r[1] for r in con.execute("PRAGMA table_info(ate_checks)")]
            if "checked_by" not in cols:          # older file: add the new column
                con.execute("ALTER TABLE ate_checks ADD COLUMN checked_by TEXT")
            # History of every tick / untick. A masters may only make the FIRST tick
            # of a report; anything after that needs a supreme account.
            con.execute("""CREATE TABLE IF NOT EXISTS ate_changes (
                               id          INTEGER PRIMARY KEY AUTOINCREMENT,
                               report_id   INTEGER NOT NULL,
                               action      TEXT NOT NULL,
                               changed_at  TEXT NOT NULL,
                               changed_by  TEXT,
                               approved_by TEXT,
                               changed_ip  TEXT)""")
            con.execute("CREATE INDEX IF NOT EXISTS ix_ate_changes_report ON ate_changes(report_id)")
    finally:
        con.close()

# ---- Notes (written by masters, readable by everyone) ---------------------
# Also in its own file, so test_reports.db is never modified.
NOTES_DB_PATH = os.path.join(BASE_DIR, "notes.db")
NOTE_COLUMN = "note"          # virtual column, not part of test_reports
MAX_NOTE_LEN = 1000


def init_notes_db():
    con = sqlite3.connect(NOTES_DB_PATH, timeout=10)
    try:
        with con:
            con.execute("""CREATE TABLE IF NOT EXISTS report_notes (
                               report_id  INTEGER PRIMARY KEY,
                               note       TEXT NOT NULL,
                               updated_at TEXT NOT NULL,
                               updated_by TEXT)""")
    finally:
        con.close()


def get_note_map(ids):
    """{report_id: {"text": ..., "at": ..., "by": ...}} for the given report ids."""
    if not ids:
        return {}
    con = sqlite3.connect(NOTES_DB_PATH, timeout=10)
    try:
        marks = ",".join("?" * len(ids))
        rows = con.execute(
            f"SELECT report_id, note, updated_at, updated_by FROM report_notes WHERE report_id IN ({marks})", ids)
        return {r[0]: {"text": r[1], "at": r[2], "by": r[3]} for r in rows}
    finally:
        con.close()


init_notes_db()


def get_ate_map(ids):
    """{report_id: {"at": ..., "ip": ..., "by": ...}} for the given report ids."""
    if not ids:
        return {}
    con = sqlite3.connect(ATE_DB_PATH, timeout=10)
    try:
        marks = ",".join("?" * len(ids))
        rows = con.execute(
            f"SELECT report_id, checked_at, checked_ip, checked_by FROM ate_checks WHERE report_id IN ({marks})", ids)
        return {r[0]: {"at": r[1], "ip": r[2], "by": r[3]} for r in rows}
    finally:
        con.close()


# ---- Modify history (who changed the ATE check, and when) -----------------
HISTORY_COLUMN = "history"    # virtual column: what happened and when
HISTORY_BY_COLUMN = "history_by"   # virtual column: who did it
HISTORY_MAX_LINES = 20        # how many changes the hover text shows


def arrange_columns(table_cols):
    """Page order: ... result, test_datetime_iso, ATE check, Modify history, Modified by, Note, (the rest)."""
    cols = [c for c in table_cols if c != "test_datetime_iso"]
    pos = cols.index("result") + 1 if "result" in cols else len(cols)
    extra = ["test_datetime_iso"] if "test_datetime_iso" in table_cols else []
    cols[pos:pos] = extra + [ATE_COLUMN, HISTORY_COLUMN, HISTORY_BY_COLUMN, NOTE_COLUMN]
    return cols


def _history_line(e):
    line = f"{'Ticked' if e['action'] == 'tick' else 'Unticked'} {e['at']} by {e['by'] or '?'}"
    if e.get("approved") and e["approved"] != e["by"]:
        line += f" (approved by {e['approved']})"
    return line


def get_history_map(ids, ate_map):
    """{report_id: {"text": newest change + time, "by": who did it, "title": all changes, newest first}}.
    A report ticked before the history existed shows its original tick."""
    entries = {}
    if ids:
        con = sqlite3.connect(ATE_DB_PATH, timeout=10)
        try:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                for rid, action, at, by, appr in con.execute(
                        "SELECT report_id, action, changed_at, changed_by, approved_by "
                        f"FROM ate_changes WHERE report_id IN ({marks}) ORDER BY id DESC", chunk):
                    entries.setdefault(rid, []).append(
                        {"action": action, "at": at, "by": by, "approved": appr})
        finally:
            con.close()
    out = {}
    for rid in ids:
        lst = entries.get(rid)
        if not lst and rid in ate_map:
            a = ate_map[rid]
            lst = [{"action": "tick", "at": a["at"], "by": a["by"], "approved": None}]
        if lst:
            lines = [_history_line(e) for e in lst[:HISTORY_MAX_LINES]]
            e = lst[0]
            who = e["by"] or "?"
            if e.get("approved") and e["approved"] != e["by"]:
                who += f" (approved by {e['approved']})"
            out[rid] = {"text": f"{'Ticked' if e['action'] == 'tick' else 'Unticked'} {e['at']}",
                        "by": who, "title": "\n".join(lines)}
    return out


init_ate_db()
check_reports_db()


def check_token():
    token = request.args.get("token") or request.headers.get("X-Token")
    if token != API_TOKEN:
        abort(401)


def connect():
    # Read-only: the web app can never modify the database
    # timeout: wait instead of failing if the scanner is busy with the file
    con = sqlite3.connect(DB_URI, uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def like_pattern(text):
    # Escape % and _ so the user's text is matched literally
    text = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{text}%"


def parse_moment(text):
    """'2026-11-20' or '2026-11-20T08:30' -> (datetime, size of that step), else (None, None).
    The step is how much time the text covers: a whole day, one minute or one second."""
    s = (text or "").strip().replace(" ", "T")
    try:
        if "T" in s:
            return (datetime.datetime.fromisoformat(s),
                    datetime.timedelta(minutes=1) if len(s) <= 16 else datetime.timedelta(seconds=1))
        return (datetime.datetime.combine(datetime.date.fromisoformat(s), datetime.time.min),
                datetime.timedelta(days=1))
    except ValueError:
        return None, None


def build_where(values, skip=()):
    clauses, params = [], []
    for col, mode in FILTERS.items():
        if col in skip:
            continue
        v = values.get(col, "").strip()
        if not v:
            continue
        if mode == "like":
            clauses.append(f"{col} LIKE ? ESCAPE '\\'")
            params.append(like_pattern(v))
        else:
            clauses.append(f"{col} = ?")
            params.append(v)
    # Date + time range on the test time (test_datetime_iso): from the first moment
    # up to the end of the last one picked (a day alone means 00:00 ... 23:59). A report without a test time never matches.
    (d_from, _), (d_to, to_step) = parse_moment(values.get("date_from")), parse_moment(values.get("date_to"))
    if d_from and d_to and d_from > d_to:
        d_from, d_to = d_to, d_from
        to_step = parse_moment(values.get("date_from"))[1]       # the step belongs to the other box now
    if d_from:
        clauses.append("test_datetime_iso >= ?")
        params.append(d_from.strftime("%Y-%m-%dT%H:%M:%S"))
    if d_to:
        clauses.append("test_datetime_iso < ?")
        params.append((d_to + to_step).strftime("%Y-%m-%dT%H:%M:%S"))     # up to the END of the minute / day picked
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


PASS_LABELS = {"PASS", "PASSED"}
FAIL_LABELS = {"FAIL", "FAILED"}


def summarize(values):
    """Counts for the Graph mode. Uses the PO / part / serial filters but ignores
    the Result filter. Both charts are counted from the SAME set of reports."""
    where, params = build_where(values, skip=("result",))
    con = connect()
    try:
        counts = con.execute(
            "SELECT UPPER(TRIM(COALESCE(result, ''))) AS r, COUNT(*) "
            f"FROM test_reports{where} GROUP BY r", params).fetchall()

        # ATE check: join with the ticks file (read-only) and split the SAME reports
        con.execute("ATTACH DATABASE ? AS ate", (ATE_DB_PATH,))
        ate_checked, ate_unchecked = con.execute(
            "SELECT COALESCE(SUM(a.report_id IS NOT NULL), 0), COALESCE(SUM(a.report_id IS NULL), 0) "
            "FROM test_reports AS t LEFT JOIN ate.ate_checks AS a ON a.report_id = t.id"
            f"{where}", params).fetchone()
    finally:
        con.close()

    total = passed = failed = 0
    other = {}
    for label, n in counts:
        total += n
        if label in PASS_LABELS:
            passed += n
        elif label in FAIL_LABELS:
            failed += n
        else:
            other[label or "(empty)"] = n
    return {"total": total, "pass": passed, "fail": failed,
            "other": sum(other.values()), "other_detail": other,
            "ate_checked": ate_checked, "ate_unchecked": ate_unchecked}


def query_reports(values, page):
    where, params = build_where(values)
    con = connect()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM test_reports{where}", params).fetchone()[0]
        cur = con.execute(
            f"SELECT * FROM test_reports{where} ORDER BY id LIMIT ? OFFSET ?",
            params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
        )
        columns = [d[0] for d in cur.description]
        rows = [dict(r) for r in cur.fetchall()]
        results = [r[0] for r in con.execute(
            "SELECT DISTINCT result FROM test_reports WHERE result IS NOT NULL AND result <> '' ORDER BY result")]
        overall = con.execute("SELECT COUNT(*) FROM test_reports").fetchone()[0]
    finally:
        con.close()
    return columns, rows, results, total, overall


# ---- Time & Shift view (calendar of the shifts) ---------------------------
# Shift 1 = 06:00-14:00, Shift 2 = 14:00-22:00, Shift 3 = 22:00-06:00 (next morning).
# A report belongs to the "shift day" it started on: a report tested at 02:00 on the
# 16th is in Shift 3 of the 15th. The time used is test_datetime_iso.
SHIFTS = [
    {"n": 1, "name": "Shift 1", "hours": "06:00 - 14:00", "start": 6},
    {"n": 2, "name": "Shift 2", "hours": "14:00 - 22:00", "start": 14},
    {"n": 3, "name": "Shift 3", "hours": "22:00 - 06:00", "start": 22},
]
SHIFT_DAY_STARTS_AT = 6        # the shift day runs from 06:00 to 06:00 the next day
DAY_LIST_LIMIT = 500           # products listed per shift in the day view (counts are always complete)

# SQL for "which shift" and "which shift day" of test_datetime_iso ('2026-10-15T22:30:00')
_SHIFT_SQL = ("CASE WHEN CAST(substr(test_datetime_iso, 12, 2) AS INTEGER) BETWEEN 6 AND 13 THEN 1 "
              "WHEN CAST(substr(test_datetime_iso, 12, 2) AS INTEGER) BETWEEN 14 AND 21 THEN 2 ELSE 3 END")
_SHIFT_DAY_SQL = "date(test_datetime_iso, '-6 hours')"


def _result_kind(result):
    r = (result or "").strip().upper()
    return "pass" if r in PASS_LABELS else "fail" if r in FAIL_LABELS else "other"


def _shift_of(hour):
    return 1 if 6 <= hour < 14 else 2 if 14 <= hour < 22 else 3


def _day_bounds(first_day, last_day):
    """ISO text of [first_day 06:00, the day after last_day 06:00)."""
    start = datetime.datetime.combine(first_day, datetime.time(SHIFT_DAY_STARTS_AT))
    end = datetime.datetime.combine(last_day + datetime.timedelta(days=1), datetime.time(SHIFT_DAY_STARTS_AT))
    return start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")


def shift_month_data(year, month):
    import calendar
    weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(year, month)   # weeks start on Sunday
    lo, hi = _day_bounds(weeks[0][0], weeks[-1][-1])
    counts = {}
    con = connect()
    try:
        for d, s, n in con.execute(
                f"SELECT {_SHIFT_DAY_SQL}, {_SHIFT_SQL}, COUNT(*) FROM test_reports "
                "WHERE test_datetime_iso >= ? AND test_datetime_iso < ? GROUP BY 1, 2", (lo, hi)):
            counts.setdefault(d, [0, 0, 0])[s - 1] = n
        unrecorded = con.execute("SELECT COUNT(*) FROM test_reports "
                                 "WHERE test_datetime_iso IS NULL OR test_datetime_iso = ''").fetchone()[0]
        overall = con.execute("SELECT COUNT(*) FROM test_reports").fetchone()[0]
    finally:
        con.close()

    today = datetime.date.today()
    totals = [0, 0, 0]
    grid = []
    for week in weeks:
        row = []
        for d in week:
            c = counts.get(d.isoformat(), [0, 0, 0])
            in_month = d.month == month
            if in_month:
                totals = [a + b for a, b in zip(totals, c)]
            row.append({"date": d.isoformat(), "day": d.day, "in_month": in_month,
                        "is_today": d == today, "shifts": c, "total": sum(c)})
        grid.append(row)
    first = datetime.date(year, month, 1)
    prev_m = (first - datetime.timedelta(days=1)).replace(day=1)
    next_m = (first + datetime.timedelta(days=32)).replace(day=1)
    return {"mode": "month", "month": f"{year:04d}-{month:02d}", "month_label": first.strftime("%B %Y"),
            "prev_month": prev_m.strftime("%Y-%m"), "next_month": next_m.strftime("%Y-%m"),
            "today_month": today.strftime("%Y-%m"), "weeks": grid, "totals": totals,
            "month_total": sum(totals), "shifts": SHIFTS, "unrecorded": unrecorded}, overall


def shift_day_data(day):
    lo, hi = _day_bounds(day, day)
    con = connect()
    try:
        rows = con.execute(
            "SELECT id, full_serial_number, result, test_datetime_iso FROM test_reports "
            "WHERE test_datetime_iso >= ? AND test_datetime_iso < ? ORDER BY test_datetime_iso, id", (lo, hi)).fetchall()
        overall = con.execute("SELECT COUNT(*) FROM test_reports").fetchone()[0]
    finally:
        con.close()

    cols = []
    for sh in SHIFTS:
        hours = [(sh["start"] + i) % 24 for i in range(8)]
        cols.append({"n": sh["n"], "name": sh["name"], "hours": sh["hours"], "count": 0,
                     "pass": 0, "fail": 0, "other": 0, "rows": [], "hour_counts": {h: 0 for h in hours},
                     "hour_order": hours})
    for r in rows:
        iso = r["test_datetime_iso"]
        hour = int(iso[11:13])
        c = cols[_shift_of(hour) - 1]
        kind = _result_kind(r["result"])
        c["count"] += 1
        c[kind] += 1
        c["hour_counts"][hour] += 1
        if len(c["rows"]) < DAY_LIST_LIMIT:
            c["rows"].append({"time": iso[11:19], "id": r["id"], "serial": r["full_serial_number"] or "",
                              "result": r["result"] or "", "kind": kind})
    peak = max([n for c in cols for n in c["hour_counts"].values()] + [1])
    for c in cols:
        c["bars"] = [{"label": f"{h:02d}", "n": c["hour_counts"][h],
                      "pct": round(c["hour_counts"][h] / peak * 100, 1)} for h in c["hour_order"]]
        c["truncated"] = c["count"] > len(c["rows"])
    return {"mode": "day", "day": day.isoformat(), "day_label": day.strftime("%A, %d %B %Y"),
            "prev_day": (day - datetime.timedelta(days=1)).isoformat(),
            "next_day": (day + datetime.timedelta(days=1)).isoformat(),
            "month": day.strftime("%Y-%m"), "month_label": day.strftime("%B %Y"),
            "cols": cols, "total": len(rows), "list_limit": DAY_LIST_LIMIT,
            "ends_label": (day + datetime.timedelta(days=1)).strftime("%d %B")}, overall


def shift_page():
    """Everyone may open this page. It only reads, and it never touches the table or graph."""
    token = request.args.get("token")
    # Which month / day to show: the link says so, otherwise the last one this browser looked at
    # (kept in the cookie), otherwise this month. So going to Table and back changes nothing.
    pos = {}
    if request.args.get("day"):
        pos = {"day": request.args["day"]}
    elif request.args.get("month"):
        pos = {"month": request.args["month"]}
    else:
        saved = session.get("shift_pos")
        pos = saved if isinstance(saved, dict) else {}

    day = parse_moment(pos.get("day", ""))[0] if pos.get("day") else None
    if day:
        ctx, overall = shift_day_data(day.date())
    else:
        try:
            first = datetime.datetime.strptime(pos.get("month", ""), "%Y-%m")
        except ValueError:
            first = datetime.date.today()
        ctx, overall = shift_month_data(first.year, first.month)
    session["shift_pos"] = {"day": ctx["day"]} if ctx["mode"] == "day" else {"month": ctx["month"]}

    # The table's search boxes (and its date range) are not used here, but they are carried
    # in every link of this page, so pressing Table / Graph again shows the same search as before.
    carried = list(FILTERS) + ([] if dates_are_auto(request.args) else ["date_from", "date_to"])
    keep = {k: request.args[k] for k in carried if k in request.args}
    keep["token"] = token
    return render_template("index.html", view="shift", modes=MODES, shift=ctx, overall=overall,
                           keep=keep, token=token)


def dates_are_auto(args):
    """True while the date range is the automatic one (last DEFAULT_DAYS days up to today).
    That is: no date in the link, or the search form sends back exactly the automatic values
    it was given (repeated in the hidden auto_from / auto_to fields) = the user did not touch them."""
    if "date_from" not in args and "date_to" not in args:
        return True
    return ("auto_from" in args and args.get("date_from", "") == args.get("auto_from")
            and args.get("date_to", "") == args.get("auto_to"))


# The pages are rebuilt from the database on every click. Tell the browser never to reuse an old copy
# (for example with the Back button), so a click always shows the newest reports.
@app.after_request
def no_stale_pages(resp):
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.route("/")
def index():
    check_token()
    if request.args.get("view") == "shift":      # the calendar of shifts has its own page code
        return shift_page()
    values = {c: request.args.get(c, "") for c in FILTERS}
    # Date range: no date in the URL (first visit) = the last DEFAULT_DAYS days up to today.
    # Dates sent but empty = all dates.
    auto_dates = dates_are_auto(request.args)
    if not auto_dates:
        values["date_from"] = request.args.get("date_from", "")
        values["date_to"] = request.args.get("date_to", "")
        # an old link with a date only ("2026-11-20") still works: show it as 00:00 / 23:59
        for key, end in (("date_from", "T00:00"), ("date_to", "T23:59")):
            v = values[key].strip()
            if len(v) == 10 and parse_moment(v)[0]:
                values[key] = v + end
    else:
        today = datetime.date.today()
        values["date_to"] = today.isoformat() + "T23:59"
        values["date_from"] = (today - datetime.timedelta(days=DEFAULT_DAYS - 1)).isoformat() + "T00:00"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1

    columns, rows, results, total, overall = query_reports(values, page)
    pages = max(1, -(-total // PAGE_SIZE))   # ceiling division

    view = request.args.get("view", DEFAULT_MODE)
    if view not in dict(MODES):
        view = DEFAULT_MODE
    stats = summarize(values) if view == "graph" else None

    # Table mode: add the virtual "ate_check" column (right after "result")
    # and load which of the shown reports are already verified.
    ate, notes, history = {}, {}, {}
    if view == "table":
        columns = arrange_columns(columns)
        ids = [r["id"] for r in rows]
        ate = get_ate_map(ids)
        history = get_history_map(ids, ate)
        notes = get_note_map(ids)       # Graph mode never reads notes

    # Current filters + token, reused by the pagination links
    keep = {k: v for k, v in values.items() if v.strip()}
    if auto_dates:
        # the automatic range is NOT put in the links: it is worked out again from today's date on every click
        keep.pop("date_from", None)
        keep.pop("date_to", None)
    else:
        keep["date_from"], keep["date_to"] = values["date_from"], values["date_to"]   # empty = "all dates", must survive paging
    keep["token"] = request.args.get("token")

    return render_template("index.html", columns=columns, rows=rows, results=results,
                           values=values, total=total, overall=overall,
                           page=page, pages=pages, keep=keep, page_size=PAGE_SIZE,
                           stats=stats, view=view, modes=MODES, default_cols=DEFAULT_COLUMNS,
                           ate=ate, notes=notes, history=history, max_note_len=MAX_NOTE_LEN,
                           can_edit=current_master() is not None, auto_dates=auto_dates,
                           token=request.args.get("token"))




@app.route("/login", methods=["GET", "POST"])
def login():
    check_token()
    token = request.args.get("token")
    view = request.args.get("view", DEFAULT_MODE)
    if view not in dict(MODES):
        view = DEFAULT_MODE
    # Two separate doors: ?kind=master (default) and ?kind=supreme
    kind = "supreme" if request.args.get("kind") == "supreme" else "master"

    error, status = None, 200
    if request.method == "POST":
        # No lock-out: a wrong password just shows the message and asks again.
        acc = accounts.authenticate(request.form.get("username", ""), request.form.get("password", ""))
        # An account at the wrong door gets the SAME message as a wrong password, so
        # nobody can learn that a username / password belongs to a supreme account.
        wrong_door = acc is not None and (acc["role"] == SUPREME_ROLE) != (kind == "supreme")
        if acc is None or wrong_door:
            error, status = "Wrong username or password.", 401
        else:
            session.clear()
            session["uid"] = acc["id"]
            session.permanent = True
            return redirect(url_for("index", token=token, view=view))
    return render_template("login.html", token=token, view=view, kind=kind, error=error), status


@app.route("/logout", methods=["POST"])
def logout():
    check_token()
    session.clear()
    return redirect(url_for("index", token=request.args.get("token")))


SUPREME_ROLE = "supreme"


def check_supreme_credentials(data):
    """The supreme username + password typed into the permission box.
    Returns (account, None) if they are right, (None, (message, http_status)) if wrong,
    and (None, None) if nothing was typed."""
    user = (data.get("approver_username") or "").strip()
    pw = data.get("approver_password") or ""
    if not user and not pw:
        return None, None
    # No lock-out here: a wrong password just shows the message and asks again.
    acc = accounts.authenticate(user, pw)
    if acc is None or acc["role"] != SUPREME_ROLE:
        return None, ("Wrong supreme username or password.", 403)
    return acc, None


@app.route("/api/ate/<int:report_id>", methods=["POST"])
def api_ate(report_id):
    check_token()
    master = current_master()
    if master is None:                      # viewers may look, but never change
        return jsonify(error="Master login required"), 401
    data = request.get_json(silent=True) or {}
    checked = bool(data.get("checked"))

    con = connect()                      # main DB: read-only, only to confirm the report exists
    try:
        exists = con.execute("SELECT 1 FROM test_reports WHERE id = ?", (report_id,)).fetchone()
    finally:
        con.close()
    if not exists:
        abort(404)

    # A supreme account that is logged in may always change a box. Anyone else needs
    # a supreme username + password typed into the permission box.
    if master["role"] == SUPREME_ROLE:
        approver = master
    else:
        approver, problem = check_supreme_credentials(data)
        if problem:
            message, status = problem
            return jsonify(error=message, need_supreme=(status == 403)), status

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ate = sqlite3.connect(ATE_DB_PATH, timeout=10, isolation_level=None)
    try:
        ate.execute("BEGIN IMMEDIATE")          # no two clicks can sneak in at the same time
        is_ticked = ate.execute("SELECT 1 FROM ate_checks WHERE report_id = ?", (report_id,)).fetchone() is not None
        had_history = ate.execute("SELECT 1 FROM ate_changes WHERE report_id = ?", (report_id,)).fetchone() is not None

        if checked != is_ticked:
            # Free for a master: the very first tick of a report that was never touched.
            # Everything else (untick, or tick again) needs a supreme account.
            if (is_ticked or had_history) and approver is None:
                ate.execute("ROLLBACK")
                return jsonify(need_supreme=True), 403
            if checked:
                ate.execute("INSERT INTO ate_checks (report_id, checked_at, checked_ip, checked_by) VALUES (?, ?, ?, ?)",
                            (report_id, now, request.remote_addr, master["username"]))
            else:
                ate.execute("DELETE FROM ate_checks WHERE report_id = ?", (report_id,))
            used_approval = (is_ticked or had_history)
            ate.execute("INSERT INTO ate_changes (report_id, action, changed_at, changed_by, approved_by, changed_ip) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (report_id, "tick" if checked else "untick", now, master["username"],
                         approver["username"] if used_approval else None, request.remote_addr))
        row = ate.execute("SELECT checked_at, checked_by FROM ate_checks WHERE report_id = ?", (report_id,)).fetchone()
        ate.execute("COMMIT")
    except Exception:
        if ate.in_transaction:
            ate.execute("ROLLBACK")
        raise
    finally:
        ate.close()
    h = get_history_map([report_id], get_ate_map([report_id])).get(report_id, {})
    return jsonify(ok=True, checked=bool(row), checked_at=row[0] if row else None,
                   checked_by=row[1] if row else None,
                   history_text=h.get("text", ""), history_by=h.get("by", ""),
                   history_title=h.get("title", ""))


@app.route("/api/note/<int:report_id>", methods=["POST"])
def api_note(report_id):
    check_token()
    master = current_master()
    if master is None:                      # viewers may read notes, never change them
        return jsonify(error="Master login required"), 401

    note = (request.get_json(silent=True) or {}).get("note", "")
    if not isinstance(note, str):
        return jsonify(error="Invalid note"), 400
    note = note.replace("\r\n", "\n").strip()
    if len(note) > MAX_NOTE_LEN:
        return jsonify(error=f"Note is too long (max {MAX_NOTE_LEN} characters)"), 400

    con = connect()                      # main DB: read-only, only to confirm the report exists
    try:
        exists = con.execute("SELECT 1 FROM test_reports WHERE id = ?", (report_id,)).fetchone()
    finally:
        con.close()
    if not exists:
        abort(404)

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db = sqlite3.connect(NOTES_DB_PATH, timeout=10)
    try:
        with db:
            if note:
                db.execute("INSERT OR REPLACE INTO report_notes (report_id, note, updated_at, updated_by) "
                           "VALUES (?, ?, ?, ?)", (report_id, note, now, master["username"]))
            else:                        # an empty note removes it
                db.execute("DELETE FROM report_notes WHERE report_id = ?", (report_id,))
    finally:
        db.close()
    return jsonify(ok=True, note=note,
                   updated_at=now if note else None,
                   updated_by=master["username"] if note else None)

# ---- Export to Excel / CSV (open to everyone, even without login) ---------
MAX_EXPORT_ROWS = 20000
EXPORT_LABELS = {"ate_check": "ATE check", "history": "Modify history", "history_by": "Modified by", "note": "Note"}
_BAD_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def export_column_order(requested):
    """The ticked columns, in the same order as on the page."""
    con = connect()
    try:
        order = [r[1] for r in con.execute("PRAGMA table_info(test_reports)")]
    finally:
        con.close()
    order = arrange_columns(order)                      # same order as on the page
    return [c for c in order if c in requested]


def _in_chunks(items, size=500):
    for i in range(0, len(items), size):
        yield items[i:i + size]


@app.route("/export", methods=["POST"])
def export():
    check_token()
    fmt = request.form.get("fmt", "xlsx")
    if fmt not in ("xlsx", "csv"):
        abort(400)
    ids = sorted({int(p) for p in request.form.get("ids", "").split(",") if p.strip().isdigit()})
    if not ids:
        return "No reports selected.", 400
    if len(ids) > MAX_EXPORT_ROWS:
        return f"Too many reports selected (max {MAX_EXPORT_ROWS}).", 400
    requested = {c.strip() for c in request.form.get("cols", "").split(",") if c.strip()}
    cols = export_column_order(requested)        # only real column names get through
    if not cols:
        return "No columns selected.", 400

    db_cols = [c for c in cols if c not in (ATE_COLUMN, HISTORY_COLUMN, HISTORY_BY_COLUMN, NOTE_COLUMN)]
    select_list = ", ".join('"%s"' % c for c in ["id"] + [c for c in db_cols if c != "id"])
    found = {}
    con = connect()                              # read-only
    try:
        for chunk in _in_chunks(ids):
            marks = ",".join("?" * len(chunk))
            for r in con.execute(f"SELECT {select_list} FROM test_reports WHERE id IN ({marks})", chunk):
                found[r["id"]] = r
    finally:
        con.close()
    ate, notes = {}, {}
    history = {}
    if ATE_COLUMN in cols or HISTORY_COLUMN in cols or HISTORY_BY_COLUMN in cols:
        for chunk in _in_chunks(ids):
            ate.update(get_ate_map(chunk))
    if HISTORY_COLUMN in cols or HISTORY_BY_COLUMN in cols:
        history = get_history_map(ids, ate)
    if NOTE_COLUMN in cols:
        for chunk in _in_chunks(ids):
            notes.update(get_note_map(chunk))

    header = [EXPORT_LABELS.get(c, c) for c in cols]
    table = []
    for rid in ids:
        r = found.get(rid)
        if r is None:
            continue
        line = []
        for c in cols:
            if c == ATE_COLUMN:
                line.append("Yes" if rid in ate else "No")
            elif c == HISTORY_COLUMN:
                line.append(history[rid]["text"] if rid in history else "")
            elif c == HISTORY_BY_COLUMN:
                line.append(history[rid]["by"] if rid in history else "")
            elif c == NOTE_COLUMN:
                line.append(notes[rid]["text"] if rid in notes else "")
            else:
                line.append(r[c] if r[c] is not None else "")
        table.append(line)

    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(header)
        for line in table:
            # a text starting with = + - @ could run as a formula in Excel: show it as plain text
            w.writerow([("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v for v in line])
        data = buf.getvalue().encode("utf-8-sig")        # BOM so Excel shows Vietnamese correctly
        return Response(data, mimetype="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="test_reports_{stamp}.csv"'})

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter
    except ImportError:
        return "Excel export needs the openpyxl package: run  pip install openpyxl  and restart. CSV export works without it.", 501
    wb = Workbook()
    ws = wb.active
    ws.title = "Test reports"
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for line in table:
        ws.append([_BAD_XML_CHARS.sub("", v) if isinstance(v, str) else v for v in line])
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"             # always plain text, never a formula
    for i, name in enumerate(header, 1):
        longest = max([len(str(name))] + [len(str(l[i - 1])) for l in table[:200]])
        ws.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 8), 60)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="test_reports_{stamp}.xlsx"'})


@app.route("/api/reports")
def api_reports():
    check_token()
    values = {c: request.args.get(c, "") for c in FILTERS}
    _, rows, _, _, _ = query_reports(values, 1)
    return jsonify(rows)


if __name__ == "__main__":
    if os.environ.get("DEV") == "1":
        app.run(host="127.0.0.1", port=5000, debug=True)
    else:
        from waitress import serve
        print("Serving on http://0.0.0.0:5000")
        serve(app, host="0.0.0.0", port=5000)

#access web link: http://127.0.0.1:5000/?token=123      

#To run:
#cd "c:\visual studio code\project\web app"
#.venv\Scripts\Activate.ps1
#$env:DEV="1"
#python app.py



