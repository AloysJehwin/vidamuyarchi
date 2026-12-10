"""The browser loop: observe → plan new fields → guard → act → verify → checkpoint, until the form is filled
(dry run: write the review packet and stop) or, for an approved application, submitted and confirmed by the
success page. Anything unexpected pauses the application with a reason and a screenshot; nothing is retried blindly."""
import hashlib
import html
import json
import time
from collections import Counter
from pathlib import Path

from urllib.parse import urlparse

import adapters
import auth
import config
import guard
import page as pg
import planner
import state
import vault


def plan_hash(plan):
    # Sign-in / sign-up pages are not part of the application you approve: they differ between runs.
    core = {k: [v.get("source"), v.get("key"), v.get("value")] for k, v in sorted(plan.items()) if not v.get("auth")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:24]


def _assign_plan_keys(obs):
    seen = Counter()
    for f in obs["fields"]:
        base = f"{f['type']}:{planner.norm_label(f.get('label', ''))}"
        seen[base] += 1
        f["plan_key"] = base if seen[base] == 1 else f"{base}#{seen[base]}"


def _action_for(field, entry):
    src, t = entry["source"], field["type"]
    if src == "file":
        return {"kind": "upload", "field": field["id"], "value": entry["value"]}
    if t in {"select", "combobox"}:
        return {"kind": "select", "field": field["id"], "value": entry["value"]}
    if t in {"radio", "checkbox"}:
        return {"kind": "check", "field": field["id"], "value": entry["value"]}
    return {"kind": "fill", "field": field["id"], "value": entry["value"]}


class Run:
    def __init__(self, job, bank, conn, llm=None, mode="dry_run", browser=None, headed=None, nav=None):
        self.job, self.bank, self.conn, self.llm, self.mode = job, bank, conn, llm, mode
        self.nav = nav            # navigator for unknown sites (llm.Escalating); falls back to llm
        self.auth = auth.Auth(self)
        self.adapter = adapters.for_job(job)
        self.browser = browser
        self.headed = config.HEADED if headed is None else headed
        app = state.application(conn, job_id=job["job_id"])
        self.plan = dict(app["plan"]) if app else {}
        self.app = app or state.save_application(conn, job["job_id"], "planned", self.plan)
        slug = f"{self.app['app_id']:05d}-{job['job_id'].replace(':', '_').replace('/', '_')[:60]}"
        self.dir = Path(config.RUNS_DIR) / slug
        self.dir.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.attempts = Counter()
        self.shots = []
        self.pending = []

    # ── helpers ────────────────────────────────────────────────────────────
    def _shot(self, page, name):
        p = self.dir / f"{self.n:03d}-{name}.png"
        try:
            page.screenshot(path=str(p), full_page=True)
            self.shots.append(p.name)
            return str(p)
        except Exception:  # noqa: BLE001
            return ""

    def _log(self, obs, action, verdict, detail="", shot=""):
        state.log_step(self.conn, self.app["app_id"], self.n, obs.get("url", ""), obs.get("fingerprint", ""),
                       action, verdict, detail, shot)
        config.log(f"[{self.job['job_id']}] #{self.n} {action.get('kind')} {verdict} {detail}".rstrip())

    def _finish(self, status, page=None, reason="", **extra):
        if page is not None:
            self._shot(page, "final")
        self.write_packet(status, reason)
        state.save_application(self.conn, self.job["job_id"], status, self.plan, packet_dir=str(self.dir),
                               error=reason or None, **extra)
        return {"ok": status in {"filled", "submitted"}, "status": status, "reason": reason,
                "app_id": self.app["app_id"], "job_id": self.job["job_id"], "packet": str(self.dir),
                "plan_hash": plan_hash(self.plan), "pending": self.pending, "steps": self.n}

    # ── review packet ──────────────────────────────────────────────────────
    def write_packet(self, status, reason=""):
        packet = {"job": {k: self.job.get(k) for k in ("job_id", "company", "title", "location", "url", "ats")},
                  "status": status, "reason": reason, "plan_hash": plan_hash(self.plan),
                  "fields": list(self.plan.values()), "pending": self.pending, "screenshots": self.shots}
        (self.dir / "packet.json").write_text(json.dumps(packet, indent=2, ensure_ascii=False), encoding="utf-8")
        rows = "".join(
            f"<tr class='{'flag' if e.get('llm_mapped') or e['source'] == 'compose' else ''}'>"
            f"<td>{html.escape(e.get('label') or '')}</td><td>{html.escape(str(e.get('value') or '—'))}</td>"
            f"<td>{e['source']}{' · ' + html.escape(e['key']) if e.get('key') else ''}</td>"
            f"<td>{html.escape(e.get('why') or '')}</td></tr>" for e in self.plan.values())
        pend = "".join(f"<li>{html.escape(p['label'] or '')} — {html.escape(p['problem'] or '')}</li>" for p in self.pending)
        imgs = "".join(f"<figure><img src='{s}'><figcaption>{s}</figcaption></figure>" for s in self.shots[-3:])
        (self.dir / "review.html").write_text(f"""<!doctype html><meta charset=utf-8>
<title>Review: {html.escape(self.job.get('company') or '')} — {html.escape(self.job.get('title') or '')}</title>
<style>body{{font:14px system-ui;margin:24px;max-width:1100px}}td,th{{border-bottom:1px solid #ddd;padding:6px;
vertical-align:top;text-align:left}}table{{border-collapse:collapse;width:100%}}tr.flag{{background:#fff6dd}}
img{{max-width:100%;border:1px solid #ccc}}</style>
<h1>{html.escape(self.job.get('company') or '')} — {html.escape(self.job.get('title') or '')}</h1>
<p>Status <b>{status}</b> {html.escape(reason)} · plan <code>{plan_hash(self.plan)}</code> ·
<a href="{html.escape(self.job.get('url') or '')}">posting</a></p>
<table><tr><th>Field</th><th>Value</th><th>Source</th><th>Why</th></tr>{rows}</table>
{'<h2>Needs your answer</h2><ul>' + pend + '</ul>' if pend else ''}{imgs}""", encoding="utf-8")

    # ── main loop ──────────────────────────────────────────────────────────
    def go(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = None
            if self.job.get("ats") == "portal" and self.browser is None:
                # Career portals with accounts: a persistent profile keeps the agent signed in between runs.
                ctx = p.chromium.launch_persistent_context(
                    str(config.CHROME_PROFILE), headless=not self.headed, channel=config.BROWSER_CHANNEL or None,
                    viewport={"width": 1280, "height": 900}, locale="en-IN")
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
            else:
                browser = self.browser or p.chromium.launch(headless=not self.headed,
                                                              channel=config.BROWSER_CHANNEL or None)
                ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-IN")
                page = ctx.new_page()
            try:
                return self._loop(page)
            except Exception as e:  # noqa: BLE001 — a crash pauses the application, it never retries a submit
                self._shot(page, "crash")
                return self._finish("paused", None, f"crash: {type(e).__name__}: {e}")
            finally:
                ctx.close()
                if browser is not None and self.browser is None:
                    browser.close()

    def _loop(self, page):
        url = self.adapter.form_url(self.job)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        self._settle(page)
        hosts = self.adapter.allowed_hosts(self.job)
        approved = self.mode == "submit"
        if approved:
            app = state.application(self.conn, app_id=self.app["app_id"])
            if app["status"] != "approved" or not app["approval_token"]:
                return self._finish(app["status"], page, "submit needs an approved application")
        started, last_fp, same_fp, submitted_click, captcha_seen = time.time(), None, 0, False, False
        last_progress = time.time()

        while self.n < config.MAX_STEPS:
            self.n += 1
            # Sign-in and sign-up often open in a new window: always work in the newest one still open.
            open_pages = [x for x in page.context.pages if not x.is_closed()]
            if open_pages and open_pages[-1] is not page:
                page = open_pages[-1]
                self._log({"url": page.url}, {"kind": "window"}, "ok", "switched to the newest window")
                self._settle(page, 8000)
            if time.time() - started > config.MAX_SECONDS:
                return self._finish("paused", page, "time budget used up")
            obs = pg.observe(page)
            _assign_plan_keys(obs)

            if self.adapter.is_success(obs):
                if submitted_click:
                    self._log(obs, {"kind": "done"}, "success")
                    return self._finish("submitted", page, "", submitted_at=state.now())
                return self._finish("paused", page, "page already shows a success message before submit")
            captcha_seen = captcha_seen or obs["captcha"]
            host = urlparse(obs["url"]).hostname or ""
            if urlparse(obs["url"]).scheme in {"http", "https"} and not guard.host_allowed(host, hosts):
                return self._finish("paused", page, f"the page left the company's sites ({host})")

            # accounts: sign in / sign up / emailed code, only when allowed
            auth.mark_fields(obs)
            auth_kind = auth.detect(obs)
            if auth_kind and not config.ALLOW_SIGNUP:
                return self._finish("paused", page, "login or account creation required (APPLY_ALLOW_SIGNUP is off)")
            if auth_kind:
                if obs["captcha"]:
                    return self._finish("handoff", page, f"{auth_kind} page has a CAPTCHA/human check: please finish "
                                        "it yourself, then run again")
                r = self.auth.handle(page, obs, auth_kind, hosts)
                if r == "acted":
                    page.wait_for_timeout(config.ACTION_DELAY_MS)
                    continue
                if isinstance(r, tuple):
                    return self._finish(r[0], page, r[1])

            # stuck detection
            if obs["fingerprint"] != last_fp:
                last_progress = time.time()
            same_fp = same_fp + 1 if obs["fingerprint"] == last_fp else 0
            last_fp = obs["fingerprint"]
            if same_fp >= config.STUCK_STEPS and time.time() - last_progress >= config.STUCK_SECONDS:
                return self._finish("paused", page, f"no progress for {same_fp} steps" +
                                    (f"; page errors: {obs['errors'][:3]}" if obs["errors"] else ""))

            visible = [f for f in obs["fields"] if not f.get("hidden") and not f.get("disabled")
                       and f["type"] != "password" and not f.get("auth_code")]
            if not any(f["type"] == "file" for f in visible) and obs.get("ats_frames") and not getattr(self, "_framed", False):
                # The company's careers page embeds the ATS form in an iframe: open the form itself.
                self._framed = True
                self._log(obs, {"kind": "goto", "url": obs["ats_frames"][0][:200]}, "ok", "embedded ATS form")
                page.goto(obs["ats_frames"][0], wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(1500)
                continue
            new_plan, pending = planner.plan_fields(visible, self.bank, self.job, self.conn, self.llm, self.plan)
            if auth_kind:
                for f in visible:
                    if f["plan_key"] in new_plan:
                        new_plan[f["plan_key"]] = {**new_plan[f["plan_key"]], "auth": True}
            self.plan = new_plan
            if pending:
                self.pending = pending
                return self._finish("needs_answers", page, f"{len(pending)} question(s) need your answer")

            # a job page with an "Apply" button and no resume upload yet: open the form before touching anything
            opener = self.adapter.open_button(obs)
            form_like = sum(f["type"] not in {"file", "checkbox"} for f in visible) >= 3
            if opener and not form_like and not getattr(self, "_opened", False):
                self._opened = True
                self._click(page, obs, opener, approved, hosts, opening=True)
                self._settle(page)
                continue

            # fill the first field that does not hold its planned value yet
            todo = None
            for f in visible:
                e = self.plan.get(f["plan_key"])
                if not e or e["source"] == "skip":
                    continue
                if not pg.values_match(f, e["value"], f.get("value")):
                    todo = (f, e)
                    break
            if todo:
                f, e = todo
                if self.attempts[f["plan_key"]] >= config.FIELD_ATTEMPTS:
                    return self._finish("paused", page, f"field {f['label']!r} would not take its value")
                self.attempts[f["plan_key"]] += 1
                action = _action_for(f, e)
                try:
                    guard.check_action(action, obs, {f["plan_key"]: e}, self.job, approved, hosts)
                except guard.Refused as r:
                    self._log(obs, action, "refused", str(r))
                    return self._finish("paused", page, f"guard refused: {r}")
                pg.act(page, action, obs)
                page.wait_for_timeout(config.ACTION_DELAY_MS)
                got = pg.read_value(page, f["id"])
                ok = pg.values_match(f, e["value"], got)
                self._log(obs, {**action, "label": f["label"]}, "ok" if ok else "mismatch", "" if ok else f"read back {got!r}")
                continue

            # all visible fields hold their planned values: move on
            if auth_kind:
                btn = auth.auth_button(obs)
                tries_key = f"auth:{auth_kind}:{obs['url'].split('?')[0]}"
                if btn and self.attempts[tries_key] >= 2:
                    return self._finish("paused", page, f"{auth_kind} did not go through after 2 tries"
                                        + (f": {obs['errors'][:2]}" if obs["errors"] else ""))
                if btn:
                    self.attempts[tries_key] += 1
                    self._click(page, obs, btn, approved, hosts, auth_click=True)
                    self._settle(page, 8000)
                    if auth_kind == "signup" and not auth.detect(pg.observe(page)) == "signup":
                        vault.mark(auth.host_of(obs), complete=True)   # the site took the new account
                    continue
            nxt = self.adapter.next_button(obs)
            if nxt:
                self._click(page, obs, nxt, approved, hosts)
                continue
            sub = self.adapter.submit_button(obs)
            onboarding = (sub and self.job.get("ats") == "portal" and config.ALLOW_SIGNUP
                          and not any(e.get("source") == "file" for e in self.plan.values())
                          and any(f["plan_key"] in self.plan for f in visible))
            if sub and not onboarding and not [e for e in self.plan.values()
                                               if not e.get("auth") and e.get("source") != "skip"]:
                sub = None        # nothing of the application is filled: not the application's submit button
            if onboarding:
                # Career portals put account set-up (country, consents) before the application; the application is
                # the part with the resume. Until the resume is in the plan, this button continues the set-up.
                for f in visible:
                    if f["plan_key"] in self.plan:
                        self.plan[f["plan_key"]] = {**self.plan[f["plan_key"]], "auth": True}
                if self.attempts[f"onboard:{obs['fingerprint']}"] < 1:
                    self.attempts[f"onboard:{obs['fingerprint']}"] += 1
                    self._click(page, obs, sub, approved, hosts, onboarding=True)
                    self._settle(page, 8000)
                    continue
                return self._finish("paused", page, "account set-up page did not move on" +
                                    (f": {obs['errors'][:2]}" if obs["errors"] else ""))
            if sub:
                self._shot(page, "filled")
                if self.mode != "submit":
                    self._log(obs, {"kind": "stop"}, "dry_run", "form filled; submit left for approval")
                    return self._finish("filled", page, "CAPTCHA on this form: you finish it and press Submit"
                                        if captcha_seen else "", captcha=1 if captcha_seen else 0)
                if captcha_seen:
                    # The agent never solves CAPTCHAs: the filled form is handed to the user to finish.
                    return self._finish("handoff", page, "form filled; CAPTCHA needs you, then press Submit yourself")
                app = state.application(self.conn, app_id=self.app["app_id"])
                if plan_hash(self.plan) != app["approval_token"]:
                    return self._finish("filled", page, "the form changed since approval; review again")
                if submitted_click:
                    seen = "; ".join(f"{r['status']} {r['body'][:160]}" for r in getattr(self, "submit_replies", [])
                                     if "graphql" in r["url"] or "apply" in r["url"] or "submit" in r["url"])
                    return self._finish("paused", page, "submit clicked but no success page: check before retrying"
                                        + (f"; errors: {obs['errors'][:3]}" if obs["errors"] else "")
                                        + (f"; site replied: {seen[:400]}" if seen else ""))
                if not state.transition(self.conn, self.app["app_id"], "approved", "submitting"):
                    return self._finish("paused", page, "application is not in 'approved' state")
                # Record what the site answers to the submit (status + start of the body): a silent refusal
                # (spam/bot check, validation) leaves no trace on the page otherwise.
                replies = []

                def _reply(resp):
                    try:
                        if resp.request.method in ("POST", "PUT") and resp.request.resource_type in ("xhr", "fetch", "document"):
                            body = ""
                            try:
                                body = resp.text()[:400]
                            except Exception:  # noqa: BLE001
                                pass
                            replies.append({"url": resp.url[:160], "status": resp.status, "body": body})
                    except Exception:  # noqa: BLE001
                        pass
                page.on("response", _reply)
                console = []
                _con = lambda m: console.append(f"{m.type}: {m.text[:200]}") if m.type in ("error", "warning") else None  # noqa: E731
                page.on("console", _con)
                self._click(page, obs, sub, approved, hosts)
                submitted_click = True
                # Uploads and bot checks can take a while: wait for the page to change before judging.
                for _ in range(20):
                    page.wait_for_timeout(1000)
                    if self.adapter.is_success(pg.observe(page)):
                        break
                page.remove_listener("response", _reply)
                page.remove_listener("console", _con)
                trail = [{"url": r["url"].split("?op=")[-1][:80], "status": r["status"], "body": r["body"][:120]}
                         for r in replies[-15:]]
                self._log(obs, {"kind": "submit_reply"}, "ok",
                          json.dumps({"requests": trail, "console": console[-8:]})[:4000])
                self.submit_replies = replies[-15:]
                continue
            opener = self.adapter.open_button(obs)
            if opener and not any(f["type"] == "file" for f in visible):
                self._click(page, obs, opener, approved, hosts, opening=True)
                page.wait_for_timeout(1500)
                continue
            pick = auth.chooser_pick(obs, hosts) if config.ALLOW_SIGNUP else None
            if pick and self.attempts[f"chooser:{pick['text']}"] < 2:
                self.attempts[f"chooser:{pick['text']}"] += 1
                self._click(page, obs, pick, approved, hosts, chooser=True)
                self._settle(page, 8000)
                continue
            choice = self._llm_navigate(obs, page, hard=same_fp >= config.NAV_ESCALATE_AFTER)
            if choice:
                self._click(page, obs, choice, approved, hosts)
                continue
            page.mouse.wheel(0, 800)
            page.wait_for_timeout(1500)
            self._log(obs, {"kind": "scroll"}, "ok")
        return self._finish("paused", page, "step budget used up")

    @staticmethod
    def _settle(page, field_wait_ms=15000):
        """Single-page forms render after load ("Fetching application form…"): wait for the network to go quiet
        and for a form control to exist before judging the page."""
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001 — some pages never go idle (analytics); that is fine
            pass
        try:
            page.wait_for_selector("input:not([type=hidden]), textarea, select", timeout=field_wait_ms)
        except Exception:  # noqa: BLE001 — a job description page has no form until "Apply" is clicked
            pass
        page.wait_for_timeout(500)

    def _click(self, page, obs, btn, approved, hosts, opening=False, auth_click=False, chooser=False,
               onboarding=False):
        action = {"kind": "click", "button": btn["id"], **({"opening": True} if opening else {}),
                  **({"auth": True} if auth_click else {}), **({"chooser": True} if chooser else {}),
                  **({"onboarding": True} if onboarding else {})}
        guard.check_action(action, obs, self.plan, self.job, approved, hosts)
        self._log(obs, {**action, "text": btn["text"]}, "ok", shot=self._shot(page, "click"))
        pg.act(page, action, obs)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(config.ACTION_DELAY_MS)

    def goal(self):
        has_account = bool(vault.get(urlparse(self.adapter.form_url(self.job) or "").hostname or ""))
        return (f"Apply to the job '{self.job.get('title')}' at {self.job.get('company')}. Reach the application "
                "form: open this job's page, press its Apply button, "
                + ("sign in (an account exists) " if has_account else
                   "sign in or create an account if the site asks (no account exists yet; prefer 'Create account') ")
                + "and move through the form's pages. Never press the final submit, never sign in with Google/"
                "LinkedIn/Facebook, never use an employee/internal sign-in, never leave the company's sites, never open a "
                "different job.")

    def _llm_navigate(self, obs, page, hard=False):
        nav = self.nav or self.llm
        if not nav or nav.name == "none":
            return None
        allowed = [b for b in pg.clickables(obs)
                   if not guard.off_limits(b) and not guard.SUBMIT_RE.match(b["text"] or "")
                   and not b.get("submit")][:120]
        if not allowed:
            return None
        ids = {b["id"] for b in allowed}
        prompt = (self.goal() + "\nAll fields the agent can fill on this page are filled. Which ONE button or link "
                  "moves toward that goal? Reply {\"id\": \"<id>\", \"why\": \"<few words>\"} or {\"none\": true}."
                  "\nPage: " + obs.get("title", "") + " " + obs["url"][:150]
                  + "\nChoices: " + json.dumps([{"id": b["id"], "text": b["text"],
                                                   **({"near": b["context"][:80]} if b.get("context") else {})}
                                                  for b in allowed], ensure_ascii=False)
                  + "\nPage text: " + obs["text"][:1500])
        try:
            png = page.screenshot()
        except Exception:  # noqa: BLE001
            png = None
        system = "You steer a browser for a job applicant. Reply with one JSON object only."
        valid = lambda r: r.get("id") in ids  # noqa: E731
        if hasattr(nav, "local"):
            reply = nav.ask_json(system, prompt, png, hard=hard, valid=valid) or {}
        else:
            reply = nav.ask_json(system, prompt, png) or {}
        pick = reply.get("id") or reply.get("button")
        choice = next((b for b in allowed if b["id"] == pick), None)
        if choice:
            config.log(f"[{self.job['job_id']}] navigator: {choice['text']!r} ({reply.get('why', '')})"
                       + (" [escalated]" if hard else ""))
        return choice
