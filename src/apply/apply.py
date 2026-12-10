#!/usr/bin/env python3
"""Apply agent CLI. Same convention as the email engine: exactly one JSON object on stdout; logs on stderr.
Exit 0 for controlled outcomes (check "ok"), 2 for crashes."""
import argparse
import json
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent  # noqa: E402
import config  # noqa: E402
import discovery  # noqa: E402
import llm as llm_mod  # noqa: E402
import planner  # noqa: E402
import state  # noqa: E402
from factbank import FactBank  # noqa: E402


def out(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False, default=str))
    sys.exit(code)


def _bank(args, allow_example=False):
    return FactBank.load(args.facts, allow_example=allow_example)


def cmd_detect(args):
    return {"ok": True, **discovery.detect(limit=args.limit)}


def cmd_discover(args):
    conn = state.connect()
    bank = _bank(args, allow_example=True)
    return {"ok": True, **discovery.discover(conn, bank)}


def cmd_jobs(args):
    conn = state.connect()
    rows = conn.execute("""SELECT j.job_id, j.company, j.title, j.location, j.posted_at, j.verdict, j.reason,
                           a.app_id, a.status FROM jobs j LEFT JOIN applications a USING(job_id)
                           WHERE (? = '' OR j.verdict = ?) ORDER BY j.posted_at DESC LIMIT ?""",
                        (args.verdict, args.verdict, args.limit)).fetchall()
    return {"ok": True, "jobs": [dict(r) for r in rows]}


def cmd_plan(args):
    """Plan from the ATS's question API without a browser (Greenhouse only for now)."""
    conn = state.connect()
    job = state.get_job(conn, args.job_id)
    if not job:
        return {"ok": False, "error": "unknown job"}
    if job["ats"] != "greenhouse":
        return {"ok": False, "error": "offline planning is Greenhouse-only; use run --dry-run"}
    fields = discovery.greenhouse_questions(job["board"], job["external_id"]) or []
    for f in fields:
        f["plan_key"] = f"{f['type']}:{planner.norm_label(f['label'])}"
    plan, pending = planner.plan_fields([f for f in fields if f["type"] != "hidden"], _bank(args), job, conn,
                                        llm_mod.get())
    return {"ok": not pending, "planned": len(plan), "pending": pending,
            "fields": [{"label": e["label"], "value": e["value"], "source": e["source"], "key": e.get("key")}
                       for e in plan.values()]}


def cmd_questions(args):
    conn = state.connect()
    rows = conn.execute("SELECT qid, label, field_type, options, first_job, asked_at FROM questions "
                        "WHERE answer IS NULL ORDER BY qid").fetchall()
    return {"ok": True, "open": [{**dict(r), "options": json.loads(r["options"] or "[]")} for r in rows]}


def save_answer(bank_path, conn, qid, text):
    row = conn.execute("SELECT norm_label, label FROM questions WHERE qid=?", (qid,)).fetchone()
    if not row:
        return {"ok": False, "error": "unknown question"}
    p = Path(bank_path)
    data = json.loads(p.read_text(encoding="utf-8"))
    data.setdefault("custom_answers", {})[row["norm_label"]] = text
    data.setdefault("_custom_answer_labels", {})[row["norm_label"]] = row["label"]
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    conn.execute("UPDATE questions SET answer=?, answered_at=? WHERE qid=?", (text, state.now(), qid))
    conn.commit()
    return {"ok": True, "qid": qid, "label": row["label"], "saved_to": str(p)}


def cmd_answer(args):
    conn = state.connect()
    bank = _bank(args)
    if bank.is_example:
        return {"ok": False, "error": "refusing to write answers into the example fact bank"}
    return save_answer(bank.path, conn, args.qid, args.text)


def _job_or_error(conn, job_id):
    job = state.get_job(conn, job_id)
    if not job:
        raise SystemExit(out({"ok": False, "error": f"unknown job {job_id}"}))
    return job


def cmd_run(args):
    conn = state.connect()
    job = _job_or_error(conn, args.job_id)
    bank = _bank(args)
    app = state.application(conn, job_id=job["job_id"])
    if app and app["status"] in {"submitting", "submitted", "confirmed"}:
        return {"ok": False, "error": f"application is {app['status']}"}
    return agent.Run(job, bank, conn, llm_mod.get(), mode="dry_run", headed=args.headed, nav=llm_mod.get_nav()).go()


def cmd_approve(args):
    conn = state.connect()
    app = state.application(conn, app_id=args.app_id)
    if not app or app["status"] != "filled":
        return {"ok": False, "error": f"only filled applications can be approved (status {app and app['status']})"}
    email = _bank(args).get("contact.email") or ""
    if not email or email.endswith(("@example.com", "@example.org")):
        return {"ok": False, "error": "contact.email in the fact bank is still a placeholder: add the agent's Gmail first"}
    token = agent.plan_hash(app["plan"])
    state.transition(conn, app["app_id"], "filled", "approved", approved_at=state.now(), approval_token=token)
    return {"ok": True, "app_id": app["app_id"], "approval_token": token}


def cmd_submit(args):
    conn = state.connect()
    app = state.application(conn, app_id=args.app_id)
    if not app or app["status"] != "approved":
        return {"ok": False, "error": f"application must be approved (status {app and app['status']})"}
    if state.submitted_today(conn) >= config.DAILY_CAP:
        return {"ok": False, "error": f"daily cap {config.DAILY_CAP} reached"}
    job = _job_or_error(conn, app["job_id"])
    return agent.Run(job, _bank(args), conn, llm_mod.get(), mode="submit", headed=args.headed,
                     nav=llm_mod.get_nav()).go()


def cmd_status(args):
    conn = state.connect()
    counts = dict(conn.execute("SELECT status, COUNT(*) FROM applications GROUP BY status").fetchall())
    jobs = dict(conn.execute("SELECT verdict, COUNT(*) FROM jobs GROUP BY verdict").fetchall())
    open_q = conn.execute("SELECT COUNT(*) FROM questions WHERE answer IS NULL").fetchone()[0]
    return {"ok": True, "applications": counts, "jobs": jobs, "open_questions": open_q,
            "submitted_24h": state.submitted_today(conn), "daily_cap": config.DAILY_CAP,
            "llm": config.LLM, "require_approval": config.REQUIRE_APPROVAL}


def cmd_mailcheck(args):
    """Log in to the agent's Gmail over IMAP and count recent mail; prints no mail content."""
    import mailbox as mb
    if not mb.configured():
        return {"ok": False, "error": "APPLY_IMAP_USER / APPLY_IMAP_PASSWORD not set in src/apply/.env"}
    msgs = mb.recent(since_days=7, limit=50)
    return {"ok": True, "user": config.IMAP_USER, "messages_last_7_days": len(msgs)}


def cmd_explore(args):
    """Find relevant openings on a company's own careers site; with --run, dry-run the first one."""
    import explore
    conn = state.connect()
    bank = _bank(args)
    out = explore.explore(args.company, conn, bank, nav=llm_mod.get_nav(), headed=args.headed, url=args.url,
                          limit=args.limit)
    if args.run and out.get("jobs"):
        job = state.get_job(conn, out["jobs"][0]["job_id"])
        out["run"] = agent.Run(job, bank, conn, llm_mod.get(), mode="dry_run", headed=args.headed,
                               nav=llm_mod.get_nav()).go()
    return out


def cmd_vault(args):
    """Accounts the agent created. 'show' prints one password, for you to sign in yourself; the agent never runs it."""
    import vault
    if args.action == "list":
        return {"ok": True, "sites": vault.sites()}
    entry = vault.get(args.site or "")
    if not entry:
        return {"ok": False, "error": f"no account saved for {args.site}"}
    return {"ok": True, "site": vault.site_key(args.site), "username": entry["username"], "password": entry["password"]}


def _next_jobs(conn, limit=200):
    """Jobs to work on now: never tried, or tried before today and left unfinished. Boards first (no accounts),
    newest postings first."""
    today = state.now()[:10]
    return conn.execute("""
        SELECT j.job_id FROM jobs j LEFT JOIN applications a USING(job_id)
        WHERE j.verdict='apply' AND (a.status IS NULL OR (a.status IN ('planned','needs_answers','paused','filled')
                                                          AND substr(a.updated_at,1,10) < ?))
        ORDER BY CASE WHEN j.ats='portal' THEN 1 ELSE 0 END, j.posted_at DESC LIMIT ?""", (today, limit)).fetchall()


def cmd_live(args):
    """The daily window: refresh boards, explore careers sites, then fill and (with APPLY_AUTO_SUBMIT) submit until
    the daily cap or the time runs out. Writes data/reports/<date>.json."""
    import time
    import explore
    started = time.time()
    deadline = started + args.hours * 3600
    conn = state.connect()
    bank = _bank(args)
    llm, nav = llm_mod.get(), llm_mod.get_nav()
    rep = {"started": state.now(), "auto_submit": config.AUTO_SUBMIT, "daily_cap": config.DAILY_CAP,
           "explored": [], "results": [], "submitted": 0, "filled_waiting": 0}
    try:
        rep["discover"] = {k: v for k, v in discovery.discover(conn, bank).items() if k != "skip_reasons"}
    except Exception as e:  # noqa: BLE001
        rep["discover"] = {"error": str(e)}
    if not args.no_explore:
        explore_until = started + args.hours * 3600 * config.LIVE_EXPLORE_SHARE
        for company in explore.sites():
            if time.time() > explore_until:
                break
            try:
                r = explore.explore(explore.sites()[company]["company"], conn, bank, nav=nav)
                rep["explored"].append({"company": company, "status": r.get("status") or r.get("error"),
                                        "jobs": len(r.get("jobs") or [])})
            except Exception as e:  # noqa: BLE001
                rep["explored"].append({"company": company, "error": f"{type(e).__name__}: {e}"[:200]})
    for (job_id,) in _next_jobs(conn):
        if time.time() > deadline or state.submitted_today(conn) >= config.DAILY_CAP:
            break
        job = state.get_job(conn, job_id)
        if state.company_recent(conn, job["company"]) >= config.PER_COMPANY_30D:
            continue
        row = {"job_id": job_id, "company": job["company"], "title": job["title"]}
        try:
            r = agent.Run(job, bank, conn, llm, mode="dry_run", nav=nav).go()
            row.update(status=r["status"], reason=r["reason"])
            app = state.application(conn, job_id=job_id)
            if r["status"] == "filled" and config.AUTO_SUBMIT and not app["captcha"]:
                token = agent.plan_hash(app["plan"])
                state.transition(conn, app["app_id"], "filled", "approved", approved_at=state.now(),
                                 approval_token=token)
                r = agent.Run(job, bank, conn, llm, mode="submit", nav=nav).go()
                row.update(status=r["status"], reason=r["reason"])
            rep["submitted"] += row["status"] == "submitted"
            rep["filled_waiting"] += row["status"] == "filled"
        except Exception as e:  # noqa: BLE001 — one bad site never stops the window
            row.update(status="error", reason=f"{type(e).__name__}: {e}"[:200])
        rep["results"].append(row)
        config.log(f"live: {row['status']} {job['company']} — {job['title']} {row.get('reason') or ''}")
    rep["finished"] = state.now()
    rep["minutes"] = round((time.time() - started) / 60)
    rep["open_questions"] = conn.execute("SELECT COUNT(*) FROM questions WHERE answer IS NULL").fetchone()[0]
    out_dir = config.DATA_DIR / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{rep['started'][:10]}.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False))
    from collections import Counter
    return {"ok": True, "submitted": rep["submitted"], "filled_waiting": rep["filled_waiting"],
            "statuses": dict(Counter(r["status"] for r in rep["results"])), "minutes": rep["minutes"],
            "open_questions": rep["open_questions"], "report": str(out_dir / f"{rep['started'][:10]}.json")}


def cmd_trial(args):
    import trial
    return trial.run_all(headed=args.headed)


def main():
    ap = argparse.ArgumentParser(prog="apply.py")
    ap.add_argument("--facts", default=None, help="fact bank path (default config/private/facts.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("detect"); s.add_argument("--limit", type=int, default=None)
    sub.add_parser("discover")
    s = sub.add_parser("jobs"); s.add_argument("--verdict", default="apply"); s.add_argument("--limit", type=int, default=50)
    s = sub.add_parser("plan"); s.add_argument("job_id")
    sub.add_parser("questions")
    s = sub.add_parser("answer"); s.add_argument("qid", type=int); s.add_argument("text")
    s = sub.add_parser("run"); s.add_argument("job_id"); s.add_argument("--headed", action="store_true")
    s = sub.add_parser("approve"); s.add_argument("app_id", type=int)
    s = sub.add_parser("submit"); s.add_argument("app_id", type=int); s.add_argument("--headed", action="store_true")
    sub.add_parser("status")
    sub.add_parser("mailcheck")
    s = sub.add_parser("live"); s.add_argument("--hours", type=float, default=config.LIVE_HOURS)
    s.add_argument("--no-explore", action="store_true")
    s = sub.add_parser("explore"); s.add_argument("company"); s.add_argument("--url"); s.add_argument("--limit", type=int)
    s.add_argument("--run", action="store_true"); s.add_argument("--headed", action="store_true")
    s = sub.add_parser("vault"); s.add_argument("action", choices=["list", "show"]); s.add_argument("site", nargs="?")
    s = sub.add_parser("trial"); s.add_argument("--headed", action="store_true")
    args = ap.parse_args()
    try:
        out(globals()[f"cmd_{args.cmd}"](args))
    except SystemExit:
        raise
    except FileNotFoundError as e:
        out({"ok": False, "error": str(e)})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        out({"ok": False, "error": f"{type(e).__name__}: {e}"}, 2)


if __name__ == "__main__":
    main()
