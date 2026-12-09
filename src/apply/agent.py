"""The browser loop: observe → plan new fields → guard → act → verify → checkpoint, until the form is filled
(dry run: write the review packet and stop) or, for an approved application, submitted and confirmed by the
success page. Anything unexpected pauses the application with a reason and a screenshot; nothing is retried blindly."""
import hashlib
import html
import json
import time
from collections import Counter
from pathlib import Path

import adapters
import config
import guard
import page as pg
import planner
import state


def plan_hash(plan):
    core = {k: [v.get("source"), v.get("key"), v.get("value")] for k, v in sorted(plan.items())}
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
    def __init__(self, job, bank, conn, llm=None, mode="dry_run", browser=None, headed=None):
        self.job, self.bank, self.conn, self.llm, self.mode = job, bank, conn, llm, mode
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
                if self.browser is None:
                    browser.close()

    def _loop(self, page):
        url = self.adapter.form_url(self.job)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(800)
        hosts = self.adapter.allowed_hosts(self.job)
        approved = self.mode == "submit"
        if approved:
            app = state.application(self.conn, app_id=self.app["app_id"])
            if app["status"] != "approved" or not app["approval_token"]:
                return self._finish(app["status"], page, "submit needs an approved application")
        started, last_fp, same_fp, submitted_click, captcha_seen = time.time(), None, 0, False, False

        while self.n < config.MAX_STEPS:
            self.n += 1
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
            if obs["password"] or obs["login_wall"]:
                return self._finish("paused", page, "login or account creation required: needs the user")

            # stuck detection
            same_fp = same_fp + 1 if obs["fingerprint"] == last_fp else 0
            last_fp = obs["fingerprint"]
            if same_fp >= config.STUCK_STEPS:
                return self._finish("paused", page, f"no progress for {same_fp} steps" +
                                    (f"; page errors: {obs['errors'][:3]}" if obs["errors"] else ""))

            visible = [f for f in obs["fields"] if not f.get("hidden") and not f.get("disabled")]
            if not any(f["type"] == "file" for f in visible) and obs.get("ats_frames") and not getattr(self, "_framed", False):
                # The company's careers page embeds the ATS form in an iframe: open the form itself.
                self._framed = True
                self._log(obs, {"kind": "goto", "url": obs["ats_frames"][0][:200]}, "ok", "embedded ATS form")
                page.goto(obs["ats_frames"][0], wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(1500)
                continue
            new_plan, pending = planner.plan_fields(visible, self.bank, self.job, self.conn, self.llm, self.plan)
            self.plan = new_plan
            if pending:
                self.pending = pending
                return self._finish("needs_answers", page, f"{len(pending)} question(s) need your answer")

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
            nxt = self.adapter.next_button(obs)
            if nxt:
                self._click(page, obs, nxt, approved, hosts)
                continue
            sub = self.adapter.submit_button(obs)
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
                    return self._finish("paused", page, "submit clicked but no success page: check before retrying"
                                        + (f"; errors: {obs['errors'][:3]}" if obs["errors"] else ""))
                if not state.transition(self.conn, self.app["app_id"], "approved", "submitting"):
                    return self._finish("paused", page, "application is not in 'approved' state")
                self._click(page, obs, sub, approved, hosts)
                submitted_click = True
                page.wait_for_timeout(2500)
                continue
            opener = self.adapter.open_button(obs)
            if opener and not any(f["type"] == "file" for f in visible):
                self._click(page, obs, opener, approved, hosts, opening=True)
                page.wait_for_timeout(1500)
                continue
            choice = self._llm_navigate(obs, page)
            if choice:
                self._click(page, obs, choice, approved, hosts)
                continue
            page.mouse.wheel(0, 800)
            self._log(obs, {"kind": "scroll"}, "ok")
        return self._finish("paused", page, "step budget used up")

    def _click(self, page, obs, btn, approved, hosts, opening=False):
        action = {"kind": "click", "button": btn["id"], **({"opening": True} if opening else {})}
        guard.check_action(action, obs, self.plan, self.job, approved, hosts)
        self._log(obs, {**action, "text": btn["text"]}, "ok", shot=self._shot(page, "click"))
        pg.act(page, action, obs)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(config.ACTION_DELAY_MS)

    def _llm_navigate(self, obs, page):
        if not self.llm or self.llm.name == "none":
            return None
        allowed = [b for b in obs["buttons"] if not guard.BUTTON_DENY.search(b["text"] or "")
                   and not guard.SUBMIT_RE.match(b["text"] or "") and not b.get("submit")]
        if not allowed:
            return None
        prompt = ("You are on a job application page. All visible fields are filled. Which ONE button moves the "
                  "application forward (never submit, never leave the site)? Reply {\"button\": \"<id>\"} or "
                  "{\"none\": true}.\nButtons: " + json.dumps([{"id": b["id"], "text": b["text"]} for b in allowed])
                  + "\nPage text: " + obs["text"][:1500])
        try:
            png = page.screenshot()
        except Exception:  # noqa: BLE001
            png = None
        reply = self.llm.ask_json("Reply with JSON only.", prompt, png) or {}
        return next((b for b in allowed if b["id"] == reply.get("button")), None)
