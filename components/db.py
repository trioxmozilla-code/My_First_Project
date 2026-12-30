"""SQLite storage for the Inspection QC Portal.

One file (data/qc.db) is created automatically next to the project. Nothing to
install and no server to run. Every function here is the only place that talks
to the database, so moving to MySQL / PostgreSQL later means changing this
file only.

A "case" is one vehicle request, identified by  "<loan_number>::<reg_no>"
(the same key app.py uses for the history popup).
"""

import json
import os
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "qc.db"

# =========================================================
# OPTIONAL REMOTE DATABASE (Turso)
#
# Locally -- and on any deployment where no Turso secrets are set -- nothing
# changes: _connect() below returns a plain local sqlite3 connection, exactly
# as before. data/qc.db still lives next to the project.
#
# On a deployment that sets TURSO_DATABASE_URL and TURSO_AUTH_TOKEN (as
# Streamlit secrets, or environment variables), _connect() instead talks to a
# permanent Turso database over the network. Turso is SQLite-compatible, so
# almost nothing else in this file needs to change -- just this adapter,
# which makes a libsql connection behave like a sqlite3 one for everything
# the rest of this file does: `with conn:` for commit/rollback, row["col"]
# and dict(row) access on results, and sqlite3.IntegrityError on duplicate
# keys. This is what makes every account, password and case created on the
# deployed app survive a reboot or redeploy, instead of resetting every time.
# =========================================================

def _turso_config():
    url = os.environ.get("TURSO_DATABASE_URL", "")
    token = os.environ.get("TURSO_AUTH_TOKEN", "")
    if not (url and token):
        try:
            import streamlit as st
            url = url or str(st.secrets.get("TURSO_DATABASE_URL", "")).strip()
            token = token or str(st.secrets.get("TURSO_AUTH_TOKEN", "")).strip()
        except Exception:
            pass
    return url, token


class _Row:
    """Acts like sqlite3.Row (row["col"], row[0], dict(row)) for a plain
    tuple returned over the libsql/Turso connection."""

    __slots__ = ("_columns", "_values")

    def __init__(self, columns, values):
        self._columns = columns
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        try:
            return self._values[self._columns.index(key)]
        except ValueError:
            raise KeyError(key)

    def keys(self):
        return list(self._columns)

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return f"_Row({dict(zip(self._columns, self._values))})"


class _RemoteCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def _row(self, values):
        if values is None:
            return None
        columns = [d[0] for d in (self._cursor.description or [])]
        return _Row(columns, tuple(values))

    def fetchone(self):
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        return [self._row(r) for r in self._cursor.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())

    def __getattr__(self, name):
        return getattr(self._cursor, name)


# A fresh libsql.connect() does a real network handshake, so calling it on
# every single _connect() (as this file does dozens of times per page) is
# what actually made the deployed app feel slow -- far more than region
# distance alone. Instead, open the connection to Turso ONCE per server
# process and reuse it for every call after that. One global lock serializes
# the actual queries (fine for a small internal team's traffic) and also
# protects the lazy, one-time creation of the shared connection.
_remote_conn = None
_remote_lock = threading.Lock()


def _remote_raw_connect(url, token):
    import libsql_experimental as libsql
    return libsql.connect(url, auth_token=token)


def _get_remote_conn(url, token):
    global _remote_conn
    if _remote_conn is None:
        _remote_conn = _remote_raw_connect(url, token)
    return _remote_conn


def _drop_remote_conn():
    global _remote_conn
    _remote_conn = None


class _RemoteConnection:
    """Wraps the one shared libsql connection so the rest of this file can
    use it exactly like the sqlite3 connection it replaces."""

    def __init__(self, url, token):
        self._url = url
        self._token = token

    def _run_once(self, fn, conn):
        try:
            return fn(conn)
        except ValueError as e:
            if "constraint failed" in str(e).lower():
                raise sqlite3.IntegrityError(str(e)) from e
            raise

    def _call(self, fn):
        with _remote_lock:
            conn = _get_remote_conn(self._url, self._token)
            try:
                return self._run_once(fn, conn)
            except sqlite3.IntegrityError:
                raise
            except Exception as first_error:
                # The shared connection may have gone stale (an idle
                # timeout, a network blip). Drop it and retry once with a
                # brand new one before giving up and reporting the
                # ORIGINAL error (clearer than whatever the retry failed
                # with, if the retry fails too).
                _drop_remote_conn()
                try:
                    conn = _get_remote_conn(self._url, self._token)
                    return self._run_once(fn, conn)
                except sqlite3.IntegrityError:
                    raise
                except Exception:
                    _drop_remote_conn()
                    raise first_error

    def execute(self, sql, params=()):
        return _RemoteCursor(self._call(lambda c: c.execute(sql, params)))

    def executemany(self, sql, seq_of_params):
        return self._call(lambda c: c.executemany(sql, seq_of_params))

    def executescript(self, script):
        return self._call(lambda c: c.executescript(script))

    def commit(self):
        self._call(lambda c: c.commit())

    def rollback(self):
        self._call(lambda c: c.rollback())

    def close(self):
        pass  # the shared connection stays open for the next call/session

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

# ---------------------------------------------------------
# TEMPORARY DEBUG LOGGING -- safe to delete once the
# "Basic Vehicle Detail resets on Approve" bug is found and fixed.
# Writes one line to data/save_debug.log every time a save happens,
# showing exactly what was about to be written for a handful of
# fields we're chasing. It never raises (wrapped in try/except) so it
# cannot break the app even if something about it goes wrong.
# ---------------------------------------------------------
_DEBUG_LOG = Path(__file__).resolve().parent.parent / "data" / "save_debug.log"
_WATCH_KEYS = (
    "Basic Vehicle Detail_Make",
    "Basic Vehicle Detail_Model",
    "Basic Vehicle Detail_Odometer Reading",
    "Documentation_Chassis Number",
    "Documentation_Engine Number",
)


def _debug_log(where, case_key, incoming_form, merged_form):
    try:
        _DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"--- {datetime.now().strftime('%d-%m-%Y %I:%M:%S %p')}  {where}  case={case_key} ---"]
        for k in _WATCH_KEYS:
            in_new = k in incoming_form
            lines.append(
                f"  {k}: incoming={'PRESENT value=' + repr(incoming_form.get(k)) if in_new else 'ABSENT'}"
                f"   ->  after merge={merged_form.get(k)!r}"
            )
        with open(_DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass

# Statuses that move a vehicle to another queue in the portal.
FINAL_STATUSES = ("Hold", "Approved", "Rejected")

_ready = False


def _connect():
    """Local storage ONLY -- used by everything except login accounts: QC
    cases, photos/videos/documents, status history, assignments, settings,
    etc. This resets on a redeploy/reboot, same as it always has (this is
    not a new limitation -- it's reverting a change that made the whole app
    too slow, since case photos/videos are too large to move over the
    network on every page without it feeling sluggish)."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _connect_users():
    """Login accounts ONLY. Small, text-only table -- fast enough in Turso
    that every account, password and role survives every redeploy/reboot,
    without the app-wide slowdown that came from also routing photos/videos
    through the network. Falls back to the same local file as _connect()
    when no Turso secrets are configured (e.g. local development)."""
    url, token = _turso_config()
    if url and token:
        return _RemoteConnection(url, token)
    return _connect()


def _ensure_schema():
    global _ready
    if _ready:
        return

    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS inspections (
                case_key   TEXT PRIMARY KEY,
                reg_no     TEXT,
                status     TEXT,
                form_json  TEXT,
                decided_by TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS photos (
                case_key       TEXT,
                photo_id       TEXT,
                name           TEXT,
                tag            TEXT,
                image_bytes    BLOB,
                original_bytes BLOB,
                position       INTEGER,
                exif_json      TEXT,
                PRIMARY KEY (case_key, photo_id)
            );

            CREATE TABLE IF NOT EXISTS videos (
                case_key TEXT,
                video_id TEXT,
                name     TEXT,
                data     BLOB,
                position INTEGER,
                PRIMARY KEY (case_key, video_id)
            );

            CREATE TABLE IF NOT EXISTS documents (
                case_key    TEXT,
                document_id TEXT,
                name        TEXT,
                doc_type    TEXT,
                data        BLOB,
                is_image    INTEGER,
                position    INTEGER,
                PRIMARY KEY (case_key, document_id)
            );

            CREATE TABLE IF NOT EXISTS status_history (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                case_key  TEXT,
                status    TEXT,
                by_user   TEXT,
                remarks   TEXT,
                at        TEXT
            );
            """
        )

        # Older databases already have a "photos" table from before the
        # exif_json column existed -- CREATE TABLE IF NOT EXISTS above is a
        # no-op for them, so add the column by hand when it's missing. New
        # rows get it from the moment a photo is uploaded; older rows simply
        # have it NULL, which every check below already treats as "no EXIF
        # available, don't flag anything for this photo."
        existing_photo_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(photos)").fetchall()
        ]
        if "exif_json" not in existing_photo_cols:
            conn.execute("ALTER TABLE photos ADD COLUMN exif_json TEXT")

    _ready = True


# ---------------------------------------------------------
# JSON helpers (form values can contain dates)
# ---------------------------------------------------------

def _encode(value):
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__date__": value.isoformat()}
    raise TypeError(f"Cannot store {type(value)}")


def _decode(obj):
    if "__datetime__" in obj:
        return datetime.fromisoformat(obj["__datetime__"])
    if "__date__" in obj:
        return date.fromisoformat(obj["__date__"])
    return obj


# ---------------------------------------------------------
# Public API
# ---------------------------------------------------------

def get_status_overrides():
    """{case_key: status} for every case that is Hold / Approved / Rejected."""
    _ensure_schema()

    marks = ",".join("?" * len(FINAL_STATUSES))

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT case_key, status FROM inspections WHERE status IN ({marks})",
            FINAL_STATUSES,
        ).fetchall()

    return {row["case_key"]: row["status"] for row in rows}


def get_decisions(status="Approved"):
    """{case_key: {'by_user', 'at'}} for every case currently in `status`."""
    _ensure_schema()

    with _connect() as conn:
        rows = conn.execute(
            "SELECT case_key, decided_by, updated_at FROM inspections "
            "WHERE status = ?",
            (status,),
        ).fetchall()

    return {
        row["case_key"]: {"by_user": row["decided_by"], "at": row["updated_at"]}
        for row in rows
    }


def count_media(case_key):
    """(number of photos, number of videos) saved for a case."""
    _ensure_schema()

    with _connect() as conn:
        photos = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE case_key = ?", (case_key,)
        ).fetchone()[0]
        videos = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE case_key = ?", (case_key,)
        ).fetchone()[0]

    return photos, videos


def get_updated_at(case_key):
    """Time text of the last save of a case (cheap: no photos are loaded)."""
    _ensure_schema()

    with _connect() as conn:
        row = conn.execute(
            "SELECT updated_at FROM inspections WHERE case_key = ?", (case_key,)
        ).fetchone()

    return row["updated_at"] if row else None


def get_status(case_key):
    _ensure_schema()

    with _connect() as conn:
        row = conn.execute(
            "SELECT status FROM inspections WHERE case_key = ?", (case_key,)
        ).fetchone()

    return row["status"] if row else None


def load_case(case_key):
    """Return everything saved for a case, or None if it was never saved."""
    _ensure_schema()

    with _connect() as conn:

        head = conn.execute(
            "SELECT * FROM inspections WHERE case_key = ?", (case_key,)
        ).fetchone()

        if head is None:
            return None

        photos = conn.execute(
            "SELECT * FROM photos WHERE case_key = ? ORDER BY position", (case_key,)
        ).fetchall()

        videos = conn.execute(
            "SELECT * FROM videos WHERE case_key = ? ORDER BY position", (case_key,)
        ).fetchall()

        documents = conn.execute(
            "SELECT * FROM documents WHERE case_key = ? ORDER BY position", (case_key,)
        ).fetchall()

    return {
        "status": head["status"],
        "updated_at": head["updated_at"],
        "decided_by": head["decided_by"],
        "form": json.loads(head["form_json"] or "{}", object_hook=_decode),
        "photos": [
            {
                "id": r["photo_id"],
                "name": r["name"],
                "tag": r["tag"],
                "image_bytes": r["image_bytes"],
                "original_bytes": r["original_bytes"],
                "exif_json": r["exif_json"],
            }
            for r in photos
        ],
        "videos": [
            {"id": r["video_id"], "name": r["name"], "bytes": r["data"]}
            for r in videos
        ],
        "documents": [
            {
                "id": r["document_id"],
                "name": r["name"],
                "doc_type": r["doc_type"],
                "bytes": r["data"],
                "is_image": bool(r["is_image"]),
            }
            for r in documents
        ],
    }


def _replace_media(conn, case_key, photos, videos, documents):
    conn.execute("DELETE FROM photos WHERE case_key = ?", (case_key,))
    conn.execute("DELETE FROM videos WHERE case_key = ?", (case_key,))
    conn.execute("DELETE FROM documents WHERE case_key = ?", (case_key,))

    conn.executemany(
        "INSERT INTO photos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                case_key,
                p["id"],
                p["name"],
                p.get("tag", "Select Part"),
                p["image_bytes"],
                p.get("original_bytes", p["image_bytes"]),
                i,
                p.get("exif_json"),
            )
            for i, p in enumerate(photos)
        ],
    )

    conn.executemany(
        "INSERT INTO videos VALUES (?, ?, ?, ?, ?)",
        [
            (case_key, v["id"], v["name"], v["bytes"], i)
            for i, v in enumerate(videos)
        ],
    )

    conn.executemany(
        "INSERT INTO documents VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                case_key,
                d["id"],
                d["name"],
                d.get("doc_type", "Select Type"),
                d["bytes"],
                int(bool(d.get("is_image"))),
                i,
            )
            for i, d in enumerate(documents)
        ],
    )


def save_media(case_key, reg_no, photos, videos, documents):
    """Save only the photos / videos / documents (used after upload or delete).

    Does not change the QC status or the status history. If the case was
    never saved before, it is created as an unfinished "Draft".
    """
    _ensure_schema()

    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO inspections "
            "(case_key, reg_no, status, form_json, decided_by, updated_at) "
            "VALUES (?, ?, 'Draft', '{}', '', ?)",
            (case_key, reg_no, datetime.now().strftime("%d-%m-%Y %I:%M %p")),
        )
        _replace_media(conn, case_key, photos, videos, documents)


def autosave_form(case_key, form):
    """Keep what has been typed so far, without touching the status or history.
    Only for a case that already exists in the database.

    Merges onto whatever is already saved instead of replacing it outright.
    If the caller's "form" dict is ever missing a field (a timing hiccup, a
    closed category, anything), this guarantees that field's last known good
    value is kept rather than silently wiped from the database."""
    _ensure_schema()

    with _connect() as conn:
        existing = conn.execute(
            "SELECT form_json FROM inspections WHERE case_key = ?", (case_key,)
        ).fetchone()
        merged = json.loads(existing["form_json"] or "{}", object_hook=_decode) if existing else {}
        merged.update(form)
        _debug_log("autosave_form", case_key, form, merged)

        conn.execute(
            "UPDATE inspections SET form_json = ? WHERE case_key = ?",
            (json.dumps(merged, default=_encode), case_key),
        )


def save_case(
    case_key,
    reg_no,
    status,
    form,
    photos,
    videos,
    documents,
    by_user="",
    remarks="",
    updated_at=None,
):
    """Save the whole inspection (form, media, status) and log the status.

    The form is merged onto whatever is already saved for this case, not
    replaced outright -- so a save that (for whatever reason) is missing a
    field can never erase that field's last known good value."""
    _ensure_schema()

    updated_at = updated_at or datetime.now().strftime("%d-%m-%Y %I:%M %p")

    with _connect() as conn:

        existing = conn.execute(
            "SELECT form_json FROM inspections WHERE case_key = ?", (case_key,)
        ).fetchone()
        merged = json.loads(existing["form_json"] or "{}", object_hook=_decode) if existing else {}
        merged.update(form)
        _debug_log(f"save_case(status={status!r})", case_key, form, merged)

        conn.execute(
            """
            INSERT INTO inspections
                (case_key, reg_no, status, form_json, decided_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(case_key) DO UPDATE SET
                reg_no = excluded.reg_no,
                status = excluded.status,
                form_json = excluded.form_json,
                decided_by = excluded.decided_by,
                updated_at = excluded.updated_at
            """,
            (
                case_key,
                reg_no,
                status,
                json.dumps(merged, default=_encode),
                by_user,
                updated_at,
            ),
        )

        _replace_media(conn, case_key, photos, videos, documents)

        conn.execute(
            "INSERT INTO status_history (case_key, status, by_user, remarks, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (case_key, status, by_user, remarks, updated_at),
        )


def get_status_history(case_key):
    """Newest first: [{'status', 'by_user', 'remarks', 'at'}, ...]"""
    _ensure_schema()

    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, by_user, remarks, at FROM status_history "
            "WHERE case_key = ? ORDER BY id DESC",
            (case_key,),
        ).fetchall()

    return [dict(row) for row in rows]


# ---------------------------------------------------------
# Assignments (who is assigned to a case, and who assigned them)
# ---------------------------------------------------------

def _ensure_assignment_table():
    _ensure_schema()

    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS assignments (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                case_key  TEXT,
                assignee  TEXT,
                by_user   TEXT,
                by_role   TEXT,
                kind      TEXT,
                at        TEXT
            )
            """
        )


def assign(case_key, assignee, by_user, by_role, kind):
    """Record an assignment. assignee = "" means the case becomes unassigned."""
    _ensure_assignment_table()

    with _connect() as conn:
        conn.execute(
            "INSERT INTO assignments (case_key, assignee, by_user, by_role, kind, at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                case_key,
                assignee or "",
                by_user,
                by_role,
                kind,
                datetime.now().strftime("%d-%m-%Y %I:%M %p"),
            ),
        )


def get_current_assignees():
    """{case_key: assignee} from the newest assignment of every case.

    An empty string means the newest action was "unassigned".
    """
    _ensure_assignment_table()

    with _connect() as conn:
        rows = conn.execute(
            "SELECT case_key, assignee FROM assignments "
            "WHERE id IN (SELECT MAX(id) FROM assignments GROUP BY case_key)"
        ).fetchall()

    return {row["case_key"]: row["assignee"] for row in rows}


def get_assignments(case_key):
    """Newest first: [{'at', 'assignee', 'by_user', 'by_role', 'kind'}, ...]"""
    _ensure_assignment_table()

    with _connect() as conn:
        rows = conn.execute(
            "SELECT at, assignee, by_user, by_role, kind FROM assignments "
            "WHERE case_key = ? ORDER BY id DESC",
            (case_key,),
        ).fetchall()

    return [dict(row) for row in rows]


# ---------------------------------------------------------
# Users (portal login accounts)
# ---------------------------------------------------------

def _ensure_users_table():
    _ensure_schema()

    with _connect_users() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username      TEXT PRIMARY KEY,
                name          TEXT,
                role          TEXT,
                password_hash TEXT,
                active        INTEGER DEFAULT 1,
                must_change   INTEGER DEFAULT 1,
                created_at    TEXT
            )
            """
        )

        # profile columns (older databases do not have them yet)
        existing = [row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()]
        for column in ("city", "employee_id", "designation"):
            if column not in existing:
                conn.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT DEFAULT ''")


def user_count():
    _ensure_users_table()

    with _connect_users() as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def create_user(username, name, role, password_hash, must_change=True,
                city="", employee_id="", designation=""):
    """Returns False when the username is already taken."""
    _ensure_users_table()

    try:
        with _connect_users() as conn:
            conn.execute(
                "INSERT INTO users (username, name, role, password_hash, active, "
                "must_change, created_at, city, employee_id, designation) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                (
                    username.lower(), name, role, password_hash, int(must_change),
                    datetime.now().strftime("%d-%m-%Y %I:%M %p"),
                    city, employee_id, designation,
                ),
            )
    except sqlite3.IntegrityError:
        return False

    return True


def get_user(username):
    _ensure_users_table()

    with _connect_users() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (str(username).lower(),)
        ).fetchone()

    return dict(row) if row else None


def list_users():
    _ensure_users_table()

    with _connect_users() as conn:
        rows = conn.execute(
            "SELECT username, name, role, active, must_change, created_at, "
            "city, employee_id, designation "
            "FROM users ORDER BY role, name"
        ).fetchall()

    return [dict(row) for row in rows]


def set_password(username, password_hash, must_change):
    _ensure_users_table()

    with _connect_users() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change = ? WHERE username = ?",
            (password_hash, int(must_change), username.lower()),
        )


def set_active(username, active):
    _ensure_users_table()

    with _connect_users() as conn:
        conn.execute(
            "UPDATE users SET active = ? WHERE username = ?",
            (int(active), username.lower()),
        )


def set_role(username, role):
    _ensure_users_table()

    with _connect_users() as conn:
        conn.execute(
            "UPDATE users SET role = ? WHERE username = ?", (role, username.lower())
        )


def delete_user(username):
    _ensure_users_table()

    with _connect_users() as conn:
        conn.execute("DELETE FROM users WHERE username = ?", (username.lower(),))


# =========================================================
# APP SETTINGS (small key/value store, e.g. the workspace rules)
# =========================================================

def get_setting(key, default=None):
    _ensure_schema()

    with _connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)"
        )
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()

    return row[0] if row else default


def set_setting(key, value):
    _ensure_schema()

    with _connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


# =========================================================
# TPA SUBMISSIONS (vehicles uploaded by the surveyor agency)
# =========================================================

def _ensure_tpa_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tpa_submissions (
            case_key      TEXT PRIMARY KEY,
            reg_no        TEXT,
            loan_number   TEXT,
            dealer        TEXT,
            city          TEXT,
            ce_name       TEXT,
            vehicle_type  TEXT,
            product_type  TEXT,
            business_type TEXT,
            odometer      INTEGER,
            remarks       TEXT,
            tpa_username  TEXT,
            tpa_name      TEXT,
            submitted_at  TEXT
        )
        """
    )

    # tables made by the first version have no ce_name column
    columns = [row[1] for row in conn.execute("PRAGMA table_info(tpa_submissions)").fetchall()]
    if "ce_name" not in columns:
        conn.execute("ALTER TABLE tpa_submissions ADD COLUMN ce_name TEXT DEFAULT ''")


def tpa_next_loan_number():
    """Reference number for a submission that has none: TPA-20261120-0001."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_tpa_table(conn)
        count = conn.execute("SELECT COUNT(*) FROM tpa_submissions").fetchone()[0]

    return f"TPA-{datetime.now():%Y%m%d}-{count + 1:04d}"


def create_tpa_submission(record, form, photos, videos, documents=()):
    """Store a TPA upload as a new case waiting for QC (status "Pending").

    Returns False when the case already exists.
    """
    _ensure_schema()
    stamp = datetime.now().strftime("%d-%m-%Y %I:%M %p")

    with _connect() as conn:
        _ensure_tpa_table(conn)

        if conn.execute(
            "SELECT 1 FROM tpa_submissions WHERE case_key = ?", (record["case_key"],)
        ).fetchone() or conn.execute(
            "SELECT 1 FROM inspections WHERE case_key = ?", (record["case_key"],)
        ).fetchone():
            return False

        conn.execute(
            "INSERT INTO tpa_submissions (case_key, reg_no, loan_number, dealer, city, "
            "ce_name, vehicle_type, product_type, business_type, odometer, remarks, "
            "tpa_username, tpa_name, submitted_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                record["case_key"], record["reg_no"], record["loan_number"],
                record["dealer"], record["city"], record.get("ce_name", ""), record["vehicle_type"],
                record["product_type"], record["business_type"],
                int(record.get("odometer") or 0), record["remarks"],
                record["tpa_username"], record["tpa_name"], datetime.now().isoformat(),
            ),
        )
        conn.execute(
            "INSERT INTO inspections "
            "(case_key, reg_no, status, form_json, decided_by, updated_at) "
            "VALUES (?, ?, 'Pending', ?, ?, ?)",
            (
                record["case_key"], record["reg_no"],
                json.dumps(form, default=_encode), record["tpa_name"], stamp,
            ),
        )
        _replace_media(conn, record["case_key"], photos, videos, list(documents))

    return True


def _tpa_rows(rows):
    out = []

    for row in rows:
        item = dict(row)
        item["submitted_at"] = datetime.fromisoformat(item["submitted_at"])
        out.append(item)

    return out


def get_tpa_submission(case_key):
    _ensure_schema()

    with _connect() as conn:
        _ensure_tpa_table(conn)
        row = conn.execute(
            "SELECT * FROM tpa_submissions WHERE case_key = ?", (case_key,)
        ).fetchone()

    return _tpa_rows([row])[0] if row else None


def list_tpa_submissions(tpa_username=None):
    """Newest first. With a username: only that person's uploads. Adds the
    current QC status and photo count."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_tpa_table(conn)
        sql = (
            "SELECT t.*, COALESCE(i.status, 'Pending') AS qc_status, "
            "(SELECT COUNT(*) FROM photos p WHERE p.case_key = t.case_key) AS photo_count "
            "FROM tpa_submissions t LEFT JOIN inspections i ON i.case_key = t.case_key"
        )
        args = ()

        if tpa_username:
            sql += " WHERE t.tpa_username = ?"
            args = (tpa_username,)

        rows = conn.execute(sql + " ORDER BY t.submitted_at DESC", args).fetchall()

    return _tpa_rows(rows)


# =========================================================
# DELETED VEHICLES
# =========================================================

def _ensure_deleted_table(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deleted_cases "
        "(case_key TEXT PRIMARY KEY, reg_no TEXT, deleted_by TEXT, deleted_at TEXT)"
    )


def delete_case(case_key, reg_no, deleted_by):
    """Remove everything saved for a vehicle and hide it from the lists.

    TPA uploads disappear completely. Vehicles that come from sample_data.py
    stay in that file, so the case is only hidden (it can be restored).
    """
    _ensure_schema()
    _ensure_assignment_table()

    with _connect() as conn:
        _ensure_tpa_table(conn)
        _ensure_deleted_table(conn)

        was_tpa = conn.execute(
            "SELECT 1 FROM tpa_submissions WHERE case_key = ?", (case_key,)
        ).fetchone()

        _ensure_photo_ai_table(conn)
        _ensure_form_ai_table(conn)

        for table in (
            "photo_ai", "form_ai", "photos", "videos", "documents", "status_history",
            "assignments", "inspections", "tpa_submissions",
        ):
            conn.execute(f"DELETE FROM {table} WHERE case_key = ?", (case_key,))

        if was_tpa:
            return

        conn.execute(
            "INSERT OR REPLACE INTO deleted_cases VALUES (?, ?, ?, ?)",
            (case_key, reg_no, deleted_by, datetime.now().strftime("%d-%m-%Y %I:%M %p")),
        )


def get_deleted_cases():
    """[{case_key, reg_no, deleted_by, deleted_at}], newest first."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_deleted_table(conn)
        rows = conn.execute("SELECT * FROM deleted_cases ORDER BY rowid DESC").fetchall()

    return [dict(r) for r in rows]


def restore_case(case_key):
    _ensure_schema()

    with _connect() as conn:
        _ensure_deleted_table(conn)
        conn.execute("DELETE FROM deleted_cases WHERE case_key = ?", (case_key,))


def update_profile(username, city, employee_id, designation):
    _ensure_users_table()

    with _connect_users() as conn:
        conn.execute(
            "UPDATE users SET city = ?, employee_id = ?, designation = ? WHERE username = ?",
            (city, employee_id, designation, username.lower()),
        )


# =========================================================
# AI PHOTO CHECK RESULTS
# =========================================================

def _ensure_photo_ai_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS photo_ai (
            case_key    TEXT,
            photo_id    TEXT,
            result_json TEXT,
            analyzed_at TEXT,
            PRIMARY KEY (case_key, photo_id)
        )
        """
    )


def save_photo_ai(case_key, results):
    """results: {photo_id: result dict}"""
    _ensure_schema()
    stamp = datetime.now().strftime("%d-%m-%Y %I:%M %p")

    with _connect() as conn:
        _ensure_photo_ai_table(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO photo_ai VALUES (?, ?, ?, ?)",
            [(case_key, pid, json.dumps(res), stamp) for pid, res in results.items()],
        )


def get_photo_tags(case_key):
    """{photo_id: tag} for a case, without loading the image bytes."""
    _ensure_schema()

    with _connect() as conn:
        rows = conn.execute(
            "SELECT photo_id, tag FROM photos WHERE case_key = ?", (case_key,)
        ).fetchall()

    return {row["photo_id"]: row["tag"] for row in rows}


def get_form(case_key):
    """The saved form answers for a case, decoded (dates included), without the media."""
    _ensure_schema()

    with _connect() as conn:
        row = conn.execute(
            "SELECT form_json FROM inspections WHERE case_key = ?", (case_key,)
        ).fetchone()

    return json.loads(row["form_json"] or "{}", object_hook=_decode) if row else {}


def get_photo_ai(case_key):
    """{photo_id: result dict}"""
    _ensure_schema()

    with _connect() as conn:
        _ensure_photo_ai_table(conn)
        rows = conn.execute(
            "SELECT photo_id, result_json FROM photo_ai WHERE case_key = ?", (case_key,)
        ).fetchall()

    return {row[0]: json.loads(row[1]) for row in rows}


def delete_photo_ai(case_key, photo_ids=None):
    """Forget AI results (all of the case, or only the given photos)."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_photo_ai_table(conn)

        if photo_ids is None:
            conn.execute("DELETE FROM photo_ai WHERE case_key = ?", (case_key,))
        else:
            conn.executemany(
                "DELETE FROM photo_ai WHERE case_key = ? AND photo_id = ?",
                [(case_key, pid) for pid in photo_ids],
            )


# =========================================================
# AI FORM SUGGESTIONS
# =========================================================

def _ensure_form_ai_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS form_ai (
            case_key    TEXT,
            field_key   TEXT,
            result_json TEXT,
            PRIMARY KEY (case_key, field_key)
        )
        """
    )


def save_form_ai(case_key, suggestions):
    """suggestions: {field_key: {value, confidence, reason}} (replaces the old set)."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_form_ai_table(conn)
        conn.execute(
            "DELETE FROM form_ai WHERE case_key = ? AND field_key NOT LIKE 'remark::%'", (case_key,)
        )
        conn.executemany(
            "INSERT INTO form_ai VALUES (?, ?, ?)",
            [(case_key, key, json.dumps(item, default=str)) for key, item in suggestions.items()],
        )


def get_form_ai(case_key):
    _ensure_schema()

    with _connect() as conn:
        _ensure_form_ai_table(conn)
        rows = conn.execute(
            "SELECT field_key, result_json FROM form_ai "
            "WHERE case_key = ? AND field_key NOT LIKE 'remark::%'", (case_key,)
        ).fetchall()

    return {row[0]: json.loads(row[1]) for row in rows}


def save_remarks(case_key, remarks):
    """remarks: {form key: text the AI wrote}. Kept so an unchanged AI text can be redone."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_form_ai_table(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO form_ai VALUES (?, ?, ?)",
            [(case_key, f"remark::{key}", json.dumps({"text": text})) for key, text in remarks.items()],
        )


def get_remarks(case_key):
    _ensure_schema()

    with _connect() as conn:
        _ensure_form_ai_table(conn)
        rows = conn.execute(
            "SELECT field_key, result_json FROM form_ai "
            "WHERE case_key = ? AND field_key LIKE 'remark::%'", (case_key,)
        ).fetchall()

    return {row[0][len("remark::"):]: json.loads(row[1])["text"] for row in rows}


# =========================================================
# AI TRAINING EXAMPLES
# =========================================================

def _ensure_example_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_examples (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            kind        TEXT,     -- "part" (which part / side) or "condition" (panel condition)
            category    TEXT,
            field       TEXT,
            value       TEXT,     -- the correct part name, or the correct condition word
            note        TEXT,
            image       BLOB,
            created_by  TEXT,
            created_at  TEXT
        )
        """
    )


def add_example(kind, category, field, value, note, image_bytes, created_by):
    _ensure_schema()

    with _connect() as conn:
        _ensure_example_table(conn)
        conn.execute(
            "INSERT INTO ai_examples (kind, category, field, value, note, image, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, category, field, value, note, image_bytes, created_by,
             datetime.now().strftime("%d-%m-%Y %I:%M %p")),
        )


def list_examples(kind=None, category=None, with_images=False):
    """Newest first. Images are only loaded when with_images is True."""
    _ensure_schema()
    columns = "id, kind, category, field, value, note, created_by, created_at"

    if with_images:
        columns += ", image"

    sql, args = f"SELECT {columns} FROM ai_examples WHERE 1 = 1", []

    if kind:
        sql += " AND kind = ?"
        args.append(kind)

    if category:
        sql += " AND category = ?"
        args.append(category)

    with _connect() as conn:
        _ensure_example_table(conn)
        rows = conn.execute(sql + " ORDER BY id DESC", args).fetchall()

    return [dict(row) for row in rows]


def get_example_image(example_id):
    _ensure_schema()

    with _connect() as conn:
        _ensure_example_table(conn)
        row = conn.execute("SELECT image FROM ai_examples WHERE id = ?", (example_id,)).fetchone()

    return row[0] if row else None


def delete_example(example_id):
    _ensure_schema()

    with _connect() as conn:
        _ensure_example_table(conn)
        conn.execute("DELETE FROM ai_examples WHERE id = ?", (example_id,))


# =========================================================
# ACTIVITY (sign-in sessions and when a case was opened) for the Monitoring page
# =========================================================

STAMP = "%Y-%m-%d %H:%M:%S"
SESSION_IDLE_MINUTES = 15       # default: no activity for this long = signed out (Workspace Rules can change it)


def _ensure_activity_tables(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            username  TEXT,
            name      TEXT,
            login_at  TEXT,
            last_seen TEXT,
            logout_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS case_opens "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, case_key TEXT, name TEXT, at TEXT)"
    )


def touch_session(username, name="", create=True, idle_minutes=SESSION_IDLE_MINUTES):
    """Call on every page run: keeps the person's session alive (last_seen). A new session
    starts after sign-in or after the idle limit. create=False never starts one (workspace tab)."""
    _ensure_schema()
    now = datetime.now()

    with _connect() as conn:
        _ensure_activity_tables(conn)
        row = conn.execute(
            "SELECT id, last_seen FROM sessions WHERE username = ? AND logout_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (username,),
        ).fetchone()

        if row and (now - datetime.strptime(row["last_seen"], STAMP)).total_seconds() \
                <= max(idle_minutes, 1) * 60:
            conn.execute("UPDATE sessions SET last_seen = ? WHERE id = ?", (now.strftime(STAMP), row["id"]))
        elif create:
            conn.execute(
                "INSERT INTO sessions (username, name, login_at, last_seen) VALUES (?, ?, ?, ?)",
                (username, name, now.strftime(STAMP), now.strftime(STAMP)),
            )


def session_expired(username, idle_minutes=SESSION_IDLE_MINUTES):
    """True when the person's open session has been quiet for longer than the idle limit."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_activity_tables(conn)
        row = conn.execute(
            "SELECT last_seen FROM sessions WHERE username = ? AND logout_at IS NULL ORDER BY id DESC LIMIT 1",
            (username,),
        ).fetchone()

    return bool(row) and idle_minutes > 0 and \
        (datetime.now() - datetime.strptime(row["last_seen"], STAMP)).total_seconds() > idle_minutes * 60


def close_session(username):
    """Sign out: the open session ends now."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_activity_tables(conn)
        conn.execute(
            "UPDATE sessions SET logout_at = ?, last_seen = ? WHERE username = ? AND logout_at IS NULL",
            (datetime.now().strftime(STAMP),) * 2 + (username,),
        )


def get_sessions():
    _ensure_schema()

    with _connect() as conn:
        _ensure_activity_tables(conn)
        rows = conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()

    return [dict(row) for row in rows]


def log_case_open(case_key, name):
    """Remember when someone opened a case. A new row is written only when the person has not
    opened it since its last status change, so the time taken counts from the real start."""
    _ensure_schema()

    with _connect() as conn:
        _ensure_activity_tables(conn)
        last_open = conn.execute(
            "SELECT MAX(at) FROM case_opens WHERE case_key = ? AND name = ?", (case_key, name)
        ).fetchone()[0]
        last_change = conn.execute(
            "SELECT at FROM status_history WHERE case_key = ? ORDER BY id DESC LIMIT 1", (case_key,)
        ).fetchone()

        if last_open and last_change:
            try:
                changed = datetime.strptime(last_change["at"], "%d-%m-%Y %I:%M %p")
            except ValueError:
                changed = None

            if changed and datetime.strptime(last_open, STAMP) < changed:
                last_open = None

        if not last_open:
            conn.execute(
                "INSERT INTO case_opens (case_key, name, at) VALUES (?, ?, ?)",
                (case_key, name, datetime.now().strftime(STAMP)),
            )


def get_case_opens():
    _ensure_schema()

    with _connect() as conn:
        _ensure_activity_tables(conn)
        rows = conn.execute("SELECT case_key, name, at FROM case_opens ORDER BY id").fetchall()

    return [dict(row) for row in rows]


def get_decision_log():
    """Every Hold / Approved / Rejected decision ever made (status_history)."""
    _ensure_schema()
    marks = ",".join("?" * len(FINAL_STATUSES))

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT case_key, status, by_user, at FROM status_history WHERE status IN ({marks}) ORDER BY id",
            FINAL_STATUSES,
        ).fetchall()

    return [dict(row) for row in rows]


# =========================================================
# LOGIN ATTEMPTS: 5 wrong passwords block the username for 5 minutes
# =========================================================

MAX_LOGIN_FAILS = 5
LOGIN_BLOCK_MINUTES = 5
LOGIN_FAILS_FORGOTTEN_AFTER_MINUTES = 30


def _ensure_attempts_table(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS login_attempts "
        "(username TEXT PRIMARY KEY, fails INTEGER, last_fail TEXT, blocked_until TEXT)"
    )


def login_blocked_seconds(username):
    """Seconds this username is still blocked (0 = not blocked)."""
    _ensure_schema()
    name = (username or "").strip().lower()[:60]

    with _connect() as conn:
        _ensure_attempts_table(conn)
        row = conn.execute("SELECT blocked_until FROM login_attempts WHERE username = ?", (name,)).fetchone()

        if not row or not row["blocked_until"]:
            return 0

        left = (datetime.strptime(row["blocked_until"], STAMP) - datetime.now()).total_seconds()

        if left <= 0:
            conn.execute("DELETE FROM login_attempts WHERE username = ?", (name,))
            return 0

        return int(left) + 1


def login_failed(username):
    """Records a wrong password. Returns (attempt number, seconds blocked: 0 if not blocked yet)."""
    _ensure_schema()
    name = (username or "").strip().lower()[:60]
    now = datetime.now()

    with _connect() as conn:
        _ensure_attempts_table(conn)
        row = conn.execute("SELECT fails, last_fail FROM login_attempts WHERE username = ?", (name,)).fetchone()
        fails = row["fails"] if row else 0

        if row and row["last_fail"] and (now - datetime.strptime(row["last_fail"], STAMP)).total_seconds() \
                > LOGIN_FAILS_FORGOTTEN_AFTER_MINUTES * 60:
            fails = 0

        fails += 1
        blocked_until = None

        if fails >= MAX_LOGIN_FAILS:
            blocked_until = (now + timedelta(minutes=LOGIN_BLOCK_MINUTES)).strftime(STAMP)

        conn.execute(
            "INSERT OR REPLACE INTO login_attempts (username, fails, last_fail, blocked_until) VALUES (?, ?, ?, ?)",
            (name, 0 if blocked_until else fails, now.strftime(STAMP), blocked_until),
        )

    return fails, (LOGIN_BLOCK_MINUTES * 60 if blocked_until else 0)


def login_succeeded(username):
    _ensure_schema()

    with _connect() as conn:
        _ensure_attempts_table(conn)
        conn.execute("DELETE FROM login_attempts WHERE username = ?", ((username or "").strip().lower()[:60],))