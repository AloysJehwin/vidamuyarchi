"""SQLite state for the apply agent. Every stage transition is a row update, so a crash resumes from the last one.

jobs          one row per posting (ats, board, external id), with triage verdict
applications  one row per attempt to apply; status walks
              planned → needs_answers → filled → approved → submitting → submitted → confirmed
              (or skipped / failed / paused)
steps         checkpoint per browser step: action, guard verdict, screenshot
questions     labels the fact bank could not answer; the user answers once, the answer goes to the bank
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,           -- ats:board:external_id
  ats TEXT, board TEXT, external_id TEXT, company TEXT, title TEXT, location TEXT,
  url TEXT, apply_url TEXT, posted_at TEXT, discovered_at TEXT,
  verdict TEXT, reason TEXT, raw TEXT
);
CREATE TABLE IF NOT EXISTS applications (
  app_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT UNIQUE REFERENCES jobs(job_id),
  status TEXT, plan TEXT, packet_dir TEXT, error TEXT,
  approved_at TEXT, approval_token TEXT, captcha INTEGER DEFAULT 0, submitted_at TEXT, confirmed_at TEXT,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  app_id INTEGER, n INTEGER, ts TEXT, url TEXT, fingerprint TEXT,
  action TEXT, verdict TEXT, detail TEXT, screenshot TEXT
);
CREATE TABLE IF NOT EXISTS questions (
  qid INTEGER PRIMARY KEY AUTOINCREMENT,
  norm_label TEXT UNIQUE, label TEXT, field_type TEXT, options TEXT,
  first_job TEXT, asked_at TEXT, answer TEXT, answered_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_app_status ON applications(status);
CREATE INDEX IF NOT EXISTS ix_steps_app ON steps(app_id);
"""


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).replace(microsecond=0).isoformat()


def connect(path=None):
    p = path or config.DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def upsert_job(conn, job):
    conn.execute("""INSERT INTO jobs(job_id, ats, board, external_id, company, title, location, url, apply_url,
                    posted_at, discovered_at, verdict, reason, raw)
                    VALUES(:job_id,:ats,:board,:external_id,:company,:title,:location,:url,:apply_url,:posted_at,
                           :discovered_at,:verdict,:reason,:raw)
                    ON CONFLICT(job_id) DO UPDATE SET title=excluded.title, location=excluded.location,
                      url=excluded.url, apply_url=excluded.apply_url, posted_at=excluded.posted_at,
                      verdict=CASE WHEN jobs.verdict='applied' THEN jobs.verdict ELSE excluded.verdict END,
                      reason=excluded.reason, raw=excluded.raw""",
                 {**job, "discovered_at": job.get("discovered_at") or now(),
                  "raw": json.dumps(job.get("raw") or {})[:200000]})


def get_job(conn, job_id):
    r = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["raw"] = json.loads(d["raw"] or "{}")
    return d


def application(conn, job_id=None, app_id=None):
    if app_id is not None:
        r = conn.execute("SELECT * FROM applications WHERE app_id=?", (app_id,)).fetchone()
    else:
        r = conn.execute("SELECT * FROM applications WHERE job_id=?", (job_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["plan"] = json.loads(d["plan"] or "{}")
    return d


def save_application(conn, job_id, status, plan=None, **extra):
    t = now()
    existing = application(conn, job_id=job_id)
    if existing is None:
        conn.execute("INSERT INTO applications(job_id, status, plan, created_at, updated_at) VALUES(?,?,?,?,?)",
                     (job_id, status, json.dumps(plan or {}), t, t))
    else:
        conn.execute("UPDATE applications SET status=?, plan=?, updated_at=? WHERE job_id=?",
                     (status, json.dumps(plan if plan is not None else existing["plan"]), t, job_id))
    for k, v in extra.items():
        conn.execute(f"UPDATE applications SET {k}=? WHERE job_id=?", (v, job_id))
    conn.commit()
    return application(conn, job_id=job_id)


def transition(conn, app_id, frm, to, **extra):
    """Compare-and-set status change; returns False if someone else moved it first."""
    sets = ", ".join(["status=?", "updated_at=?"] + [f"{k}=?" for k in extra])
    cur = conn.execute(f"UPDATE applications SET {sets} WHERE app_id=? AND status=?",
                       (to, now(), *extra.values(), app_id, frm))
    conn.commit()
    return cur.rowcount == 1


def log_step(conn, app_id, n, url, fingerprint, action, verdict, detail="", screenshot=""):
    conn.execute("""INSERT INTO steps(app_id, n, ts, url, fingerprint, action, verdict, detail, screenshot)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                 (app_id, n, now(), url, fingerprint, json.dumps(action), verdict, detail, screenshot))
    conn.commit()


def queue_question(conn, norm_label, label, field_type, options, job_id):
    conn.execute("""INSERT INTO questions(norm_label, label, field_type, options, first_job, asked_at)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(norm_label) DO NOTHING""",
                 (norm_label, label, field_type, json.dumps(options or []), job_id, now()))
    conn.commit()


def answered(conn, norm_label):
    r = conn.execute("SELECT answer FROM questions WHERE norm_label=? AND answer IS NOT NULL", (norm_label,)).fetchone()
    return r[0] if r else None


def submitted_today(conn):
    return conn.execute("SELECT COUNT(*) FROM applications WHERE submitted_at >= ?",
                        (ago(hours=24),)).fetchone()[0]


def company_recent(conn, company, days=30):
    return conn.execute("""SELECT COUNT(*) FROM applications a JOIN jobs j USING(job_id)
                           WHERE lower(j.company)=lower(?) AND a.status IN ('approved','submitting','submitted','confirmed')
                           AND a.updated_at >= ?""", (company, ago(days=days))).fetchone()[0]
