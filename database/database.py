import sqlite3
from pathlib import Path
from datetime import datetime, timezone

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "opsbot.db"

class ClosingConnection(sqlite3.Connection):
    """`with connect() as con:` commits (or rolls back) and then closes, unlike plain sqlite3."""

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()

def connect():
    DB_PATH.parent.mkdir(exist_ok=True)
    return sqlite3.connect(DB_PATH, factory=ClosingConnection)

def init_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS verified_users (
            discord_user_id INTEGER PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            verified_at TEXT NOT NULL,
            last_sync_at TEXT
        );
        CREATE TABLE IF NOT EXISTS verification_codes (
            discord_user_id INTEGER PRIMARY KEY,
            email TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            last_sent_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            discord_user_id INTEGER,
            email TEXT,
            action TEXT NOT NULL,
            details TEXT
        );
        CREATE TABLE IF NOT EXISTS wiw_check_sent (
            day TEXT NOT NULL,
            recipient TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            PRIMARY KEY (day, recipient)
        );
        """)

def now():
    return datetime.now(timezone.utc).isoformat()

def audit(user_id, email, action, details=""):
    with connect() as con:
        con.execute(
            "INSERT INTO audit_log(timestamp,discord_user_id,email,action,details) VALUES(?,?,?,?,?)",
            (now(), user_id, email, action, details)
        )

def count_audit_since(action, since, user_id=None, email=None, details=None):
    clauses, params = ["action=?", "timestamp>=?"], [action, since]
    if user_id is not None:
        clauses.append("discord_user_id=?"); params.append(user_id)
    if email is not None:
        clauses.append("lower(email)=lower(?)"); params.append(email)
    if details is not None:
        clauses.append("details=?"); params.append(details)
    with connect() as con:
        return con.execute(f"SELECT count(*) FROM audit_log WHERE {' AND '.join(clauses)}", params).fetchone()[0]

def get_verified_user(user_id):
    with connect() as con:
        row = con.execute(
            "SELECT discord_user_id,email,verified_at,last_sync_at FROM verified_users WHERE discord_user_id=?",
            (user_id,)
        ).fetchone()
    return row

def get_verified_by_email(email):
    with connect() as con:
        return con.execute(
            "SELECT discord_user_id,email FROM verified_users WHERE lower(email)=lower(?)",
            (email,)
        ).fetchone()

def save_verified_user(user_id, email):
    with connect() as con:
        con.execute("""
        INSERT INTO verified_users(discord_user_id,email,verified_at,last_sync_at)
        VALUES(?,?,?,NULL)
        ON CONFLICT(discord_user_id) DO UPDATE SET email=excluded.email, verified_at=excluded.verified_at
        """, (user_id, email, now()))

def list_verified_users():
    with connect() as con:
        return con.execute("SELECT discord_user_id,email FROM verified_users").fetchall()

def delete_verified_user(user_id):
    with connect() as con:
        con.execute("DELETE FROM verified_users WHERE discord_user_id=?", (user_id,))
        con.execute("DELETE FROM verification_codes WHERE discord_user_id=?", (user_id,))

def touch_sync(user_id):
    with connect() as con:
        con.execute("UPDATE verified_users SET last_sync_at=? WHERE discord_user_id=?", (now(), user_id))

def save_code(user_id, email, code_hash, expires_at):
    ts = now()
    with connect() as con:
        con.execute("""
        INSERT INTO verification_codes(discord_user_id,email,code_hash,expires_at,attempts,created_at,last_sent_at)
        VALUES(?,?,?,?,0,?,?)
        ON CONFLICT(discord_user_id) DO UPDATE SET
          email=excluded.email, code_hash=excluded.code_hash, expires_at=excluded.expires_at,
          attempts=0, created_at=excluded.created_at, last_sent_at=excluded.last_sent_at
        """, (user_id,email,code_hash,expires_at,ts,ts))

def get_code(user_id):
    with connect() as con:
        return con.execute("""
        SELECT email,code_hash,expires_at,attempts,last_sent_at
        FROM verification_codes WHERE discord_user_id=?
        """, (user_id,)).fetchone()

def increment_attempts(user_id):
    with connect() as con:
        con.execute("UPDATE verification_codes SET attempts=attempts+1 WHERE discord_user_id=?", (user_id,))

def delete_code(user_id):
    with connect() as con:
        con.execute("DELETE FROM verification_codes WHERE discord_user_id=?", (user_id,))

def wiw_check_was_sent(day, recipient):
    """Whether the nightly When I Work check already sent this message (recipient key) for this day."""
    with connect() as con:
        return con.execute("SELECT 1 FROM wiw_check_sent WHERE day=? AND recipient=?", (day, recipient)).fetchone() is not None

def mark_wiw_check_sent(day, recipient):
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO wiw_check_sent(day,recipient,sent_at) VALUES(?,?,?)", (day, recipient, now()))

def pending_adjustments(since, until):
    """Pending timesheet adjustment requests whose shift starts between `since` and `until` (YYYY-MM-DD, New York,
    inclusive), as (employee name, start_time_et, review channel id, review message id), oldest first."""
    try:
        with connect() as con:
            return con.execute(
                "SELECT employee_name, start_time_et, review_channel_id, review_message_id FROM form_submissions "
                "WHERE form_type='when_i_work' AND form_subtype='timesheet_adjustment' AND status = 'Pending' "
                "AND substr(start_time_et, 1, 10) BETWEEN ? AND ? ORDER BY start_time_et",
                (since, until),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return []


def emergency_releases(since, until):
    """Emergency shift releases (the /workflow When I Work form) that are not Rejected, for shifts starting between
    `since` and `until` (YYYY-MM-DD, New York, inclusive), as (discord_user_id, lower-cased email, start_time_et).
    The form records only the shift's start."""
    try:
        with connect() as con:
            return con.execute(
                "SELECT discord_user_id, lower(employee_email), start_time_et FROM form_submissions "
                "WHERE form_type='when_i_work' AND form_subtype='emergency_shift_release' AND status != 'Rejected' "
                "AND substr(start_time_et, 1, 10) BETWEEN ? AND ?",
                (since, until),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return []


def timesheet_adjustments(since, until):
    """Timesheet adjustment requests (the /workflow When I Work form) that are not Rejected and whose shift starts
    between `since` and `until` (YYYY-MM-DD, New York, inclusive), as
    (discord_user_id, lower-cased email, start_time_et, end_time_et, status, review_channel_id, review_message_id)
    with ISO times. The review ids locate the request's card in Discord."""
    try:
        with connect() as con:
            return con.execute(
                "SELECT discord_user_id, lower(employee_email), start_time_et, end_time_et, status, review_channel_id, "
                "review_message_id FROM form_submissions "
                "WHERE form_type='when_i_work' AND form_subtype='timesheet_adjustment' AND status != 'Rejected' "
                "AND substr(start_time_et, 1, 10) BETWEEN ? AND ?",
                (since, until),
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return []  # forms not set up in this database yet
