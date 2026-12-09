"""End-to-end trial on the local sample forms in trial_forms/, with the fictional example fact bank and a scripted
stand-in for the LLM. Nothing leaves this machine. Runs in a throwaway data directory.

Covers: guard unit checks, option mapping, a Greenhouse-like form, a Lever-like form (radios, consent checkbox,
wrapped labels), and a two-page form that needs an LLM mapping plus two answers from the user before it can be
approved and submitted."""
import json
import shutil
import tempfile
from pathlib import Path

import config

HERE = Path(__file__).resolve().parent
FORMS = HERE / "trial_forms"

SCRIPT = {
    "highest level of education": {"fact": "answers.highest_education", "option": "Bachelors (B.E./B.Tech)"},
    "security clearance": {"ask_user": True},
}

USER_ANSWERS = {  # what the user would type for the queued questions
    "security clearance": "No",
    "agree to the terms": "Yes",
    "expected ctc": "18",
}


def _check(name, cond, detail=""):
    return {"check": name, "ok": bool(cond), **({"detail": detail} if detail and not cond else {})}


def unit_checks(bank):
    import guard
    import questions
    vocab = bank.vocabulary()
    job = {"company": "Acme Cloud", "title": "Software Engineer"}
    invented = guard.claim_check("I have 5 years of Rust experience at Google and led a team of 12.", vocab)
    honest = guard.claim_check(bank.get("essays.why_company", company="Acme Cloud"), vocab, ("Acme Cloud",))
    from_bullets = guard.claim_check("I built a payments reconciliation service in Go that processes 2 million events "
                                     "a day, and owned the PostgreSQL schema migrations for the billing team.", vocab)
    fake_link = guard.claim_check("See https://evil.example.com/me for more.", vocab)
    obs = {"fields": [], "buttons": [{"id": "b1", "text": "Submit Application", "submit": True},
                                     {"id": "b2", "text": "Apply with LinkedIn", "href": "https://www.linkedin.com/x"}]}
    def refused(action, approved=False):
        try:
            guard.check_action(action, obs, {}, job, approved)
            return False
        except guard.Refused:
            return True
    opts = lambda *xs: [{"label": x} for x in xs]  # noqa: E731
    return [
        _check("claim check rejects invented years/tech/employer", len(invented) >= 3, invented),
        _check("claim check passes the bank's own essay", honest == [], honest),
        _check("claim check passes text built from resume bullets", from_bullets == [], from_bullets),
        _check("claim check rejects a link not in the bank", bool(fake_link), fake_link),
        _check("guard refuses submit without approval", refused({"kind": "click", "button": "b1"})),
        _check("guard allows submit once approved", not refused({"kind": "click", "button": "b1"}, approved=True)),
        _check("guard refuses 'Apply with LinkedIn'", refused({"kind": "click", "button": "b2"}, approved=True)),
        _check("option: 3 years → '3-5 years'", questions.map_option("3", opts("Less than 1 year", "1-2 years", "3-5 years", "5+ years")) == "3-5 years"),
        _check("option: 0.5 years → 'Less than 1 year'", questions.map_option("0.5", opts("Less than 1 year", "1-2 years")) == "Less than 1 year"),
        _check("option: decline variants", questions.map_option("Decline to self-identify", opts("Male", "Female", "I don't wish to answer")) == "I don't wish to answer"),
        _check("option: Yes ↔ 'Yes, I am authorized'", questions.map_option("Yes", opts("Yes, I am authorized", "No, I am not")) == "Yes, I am authorized"),
        _check("option: no guess when ambiguous", questions.map_option("Bachelor's Degree", opts("Bachelors (B.E./B.Tech)", "Masters")) is None),
        _check("rule: US sponsorship kept apart", questions.match("Will you require H-1B sponsorship to work in the United States?") == ("fact", "answers.sponsorship_required_us")),
        _check("rule: 'hardest you've ever worked on' is not 'previously worked here'",
               questions.match("What's the hardest you've ever worked on something?") != ("fact", "answers.previously_employed_here")),
        _check("rule: 'Have you previously worked for Acme?' is", questions.match("Have you previously worked for Acme?") == ("fact", "answers.previously_employed_here")),
        _check("rule: authorised-to-work beats country", questions.match("Are you legally authorised to work full-time in the country this job is in?") == ("fact", "answers.work_authorization_india")),
        _check("rule: skill years", questions.match("How many years of experience do you have with Go?") == ("skill", "Go")),
        _check("hosts: own Workday tenant allowed, another company's refused",
               guard.host_allowed("nvidia.wd5.myworkdayjobs.com", ["tenant:nvidia"])
               and not guard.host_allowed("adobe.wd5.myworkdayjobs.com", ["tenant:nvidia"])),
        _check("hosts: look-alike domain refused", not guard.host_allowed("microsoft.com.evil.io", ["microsoft.com"])),
        _check("secret: password refused in a text field", _secret_refused(guard, "text", "https://login.live.com/")),
        _check("secret: password refused on another site", _secret_refused(guard, "password", "https://evil.io/login")),
        _check("secret: password allowed on its own site", not _secret_refused(guard, "password", "https://login.live.com/")),
    ]


def _secret_refused(guard, ftype, url):
    obs = {"url": url, "fields": [{"id": "f1", "type": ftype, "label": "Password"}]}
    try:
        guard.check_secret({"kind": "password", "field": "f1", "value": "Pw-123456789abc"}, obs, ["live.com"],
                           "Pw-123456789abc")
        return False
    except guard.Refused:
        return True


def run_all(headed=False):
    tmp = Path(tempfile.mkdtemp(prefix="apply-trial-"))
    config.DATA_DIR, config.DB_PATH, config.RUNS_DIR, config.LOG_FILE = tmp, tmp / "apply.db", tmp / "runs", tmp / "apply.log"
    facts = json.loads(config.FACTS_EXAMPLE.read_text(encoding="utf-8"))
    resume = tmp / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4\n% trial resume\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    facts["resume_file"] = str(resume)
    facts["excluded_companies"] = []
    facts_path = tmp / "facts.json"
    facts_path.write_text(json.dumps(facts, indent=2), encoding="utf-8")

    import agent
    import apply as cli
    import llm as llm_mod
    import state
    from factbank import FactBank

    conn = state.connect()
    llm = llm_mod.Scripted(SCRIPT)
    results = {"ok": True, "data_dir": str(tmp), "unit": unit_checks(FactBank.load(facts_path)), "forms": []}

    forms = [("greenhouse", "greenhouse_like.html", "Acme Cloud", "Software Engineer, Backend"),
             ("lever", "lever_like.html", "Globex", "Backend Engineer"),
             ("generic", "multistep_tricky.html", "Initech", "Platform Engineer")]
    for ats, fname, company, title in forms:
        url = (FORMS / fname).as_uri()
        job = {"job_id": f"trial:{fname}", "ats": ats, "board": "trial", "external_id": fname, "company": company,
               "title": title, "location": "Bengaluru", "url": url, "apply_url": url, "posted_at": state.now(),
               "verdict": "apply", "reason": "", "raw": {}}
        if ats == "lever":  # the Lever adapter appends /apply to hosted URLs; trial pages are the form itself
            job["apply_url"] = job["url"] = url.rsplit("/", 1)[0] + "/" + fname
        state.upsert_job(conn, job)
        conn.commit()
        job = state.get_job(conn, job["job_id"])
        if ats == "lever":
            import adapters
            adapters.ADAPTERS["lever"].form_url = lambda j: j["url"]
        story = []

        bank = FactBank.load(facts_path)
        r = agent.Run(job, bank, conn, llm, mode="dry_run", headed=headed).go()
        story.append({"step": "dry run", "status": r["status"], "reason": r["reason"],
                      "pending": [p["label"] for p in r["pending"]]})
        if r["status"] == "needs_answers":
            for q in conn.execute("SELECT qid, label FROM questions WHERE answer IS NULL").fetchall():
                ans = next((v for k, v in USER_ANSWERS.items() if k in q["label"].lower()), None)
                if ans is not None:
                    cli.save_answer(facts_path, conn, q["qid"], ans)
                    story.append({"step": "user answers", "question": q["label"], "answer": ans})
            bank = FactBank.load(facts_path)
            r = agent.Run(job, bank, conn, llm, mode="dry_run", headed=headed).go()
            story.append({"step": "dry run again", "status": r["status"], "reason": r["reason"]})
        if r["status"] == "filled":
            app = state.application(conn, job_id=job["job_id"])
            token = agent.plan_hash(app["plan"])
            state.transition(conn, app["app_id"], "filled", "approved", approved_at=state.now(), approval_token=token)
            story.append({"step": "approved", "plan_hash": token})
            r = agent.Run(job, FactBank.load(facts_path), conn, llm, mode="submit", headed=headed).go()
            story.append({"step": "submit", "status": r["status"], "reason": r["reason"]})
        app = state.application(conn, job_id=job["job_id"])
        fields = [{"label": e["label"], "value": e["value"], "source": e["source"],
                   **({"llm": True} if e.get("llm_mapped") else {})} for e in app["plan"].values()]
        ok = app["status"] == "submitted"
        results["ok"] &= ok
        results["forms"].append({"form": fname, "final_status": app["status"], "ok": ok, "story": story,
                                 "fields": fields, "packet": r["packet"]})
    results["portal"] = run_portal(conn, facts_path, llm, headed, tmp)
    results["ok"] &= results["portal"]["ok"]
    results["ok"] &= all(c["ok"] for c in results["unit"])
    results["llm_calls"] = len(llm.calls)
    (tmp / "trial_report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def run_portal(conn, facts_path, llm, headed, tmp):
    """A company careers site with search, sign-in, sign-up (password + terms), an emailed code and the form."""
    import agent
    import apply as cli
    import explore
    import mailbox
    import state
    import vault
    from factbank import FactBank
    config.ALLOW_SIGNUP = True
    config.VAULT_FILE, config.VAULT_KEY_FILE, config.CHROME_PROFILE = tmp / "vault.bin", tmp / "vault.key", tmp / "profile"
    config.CODE_WAIT_SECONDS = 5
    mailbox.find_code = lambda hint, since=None, since_days=1: "482913" if hint == "umbrella" else None
    story = []
    start = (FORMS / "portal_careers.html").as_uri()
    found = explore.explore("Umbrella Systems", conn, FactBank.load(facts_path), nav=llm, headed=headed, url=start, limit=1)
    story.append({"step": "explore", "status": found["status"], "jobs": [j["title"] for j in found.get("jobs", [])],
                  "log": found.get("steps")})
    if not found.get("jobs"):
        return {"ok": False, "story": story}
    job = state.get_job(conn, found["jobs"][0]["job_id"])
    r = None
    for attempt in range(3):
        r = agent.Run(job, FactBank.load(facts_path), conn, llm, mode="dry_run", headed=headed).go()
        story.append({"step": f"dry run {attempt + 1}", "status": r["status"], "reason": r["reason"],
                      "pending": [p["label"] for p in r["pending"]]})
        if r["status"] != "needs_answers":
            break
        for q in conn.execute("SELECT qid, label FROM questions WHERE answer IS NULL").fetchall():
            ans = next((v for k, v in USER_ANSWERS.items() if k in q["label"].lower()), None)
            if ans is not None:
                cli.save_answer(facts_path, conn, q["qid"], ans)
                story.append({"step": "user answers", "question": q["label"], "answer": ans})
    if r["status"] == "filled":
        app = state.application(conn, job_id=job["job_id"])
        token = agent.plan_hash(app["plan"])
        state.transition(conn, app["app_id"], "filled", "approved", approved_at=state.now(), approval_token=token)
        r = agent.Run(job, FactBank.load(facts_path), conn, llm, mode="submit", headed=headed).go()
        story.append({"step": "submit (signs in with the saved account)", "status": r["status"], "reason": r["reason"]})
    accounts = vault.sites()
    pw = vault.get("local")["password"] if vault.get("local") else None
    # The browser profile is the site's own storage (this fake site keeps the password in localStorage); the check is
    # that the agent's DB, logs, packets and screenshots never hold it.
    leaked = [str(f.relative_to(tmp)) for f in tmp.rglob("*") if f.is_file() and pw and "profile" not in f.parts
              and f.suffix in
              {".json", ".html", ".log", ".db", ".txt"} and pw.encode() in f.read_bytes()]
    story.append({"step": "vault", "accounts": accounts, "password_found_in_files": leaked})
    ok = r["status"] == "submitted" and not leaked and bool(accounts)
    return {"ok": ok, "final_status": r["status"], "story": story}


if __name__ == "__main__":
    print(json.dumps(run_all(), indent=2, ensure_ascii=False))
