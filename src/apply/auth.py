"""Sign-in, sign-up and email verification on career sites, so the agent can reach forms behind an account.

Only with APPLY_ALLOW_SIGNUP=true. The account's email is the agent's Gmail (contact.email); the password comes from
the vault (one random password per site) and is typed only on that site; emailed codes and verify links come from the
agent's inbox and must arrive after the agent asked for them. Everything else on a sign-up page (name, country) goes
through the normal planner and guard, so a sign-up form cannot be filled with anything outside the fact bank, and
anything the bank does not know (a birth date, say) is asked once. A CAPTCHA or a phone/SMS check stops here and is
handed to the user: the agent never solves them."""
import re
from urllib.parse import urlparse

import config
import guard
import mailbox
import page as pg
import state
import vault

CODE_LABEL = re.compile(r"\b(verification|security|one[- ]time|confirmation|access|email)\s*code\b|^\s*code\s*\*?\s*$|"
                        r"\botp\b|\bpasscode\b|enter (the )?code", re.I)
NOT_CODE = re.compile(r"zip|postal|post code|country|area code|promo|referral|discount|coupon|dial", re.I)
PHONE_CHECK = re.compile(r"verify (your )?(phone|mobile)|(code|text) (we )?sent to (your )?(phone|mobile|\+\d)|"
                         r"text message|\bsms\b", re.I)
SIGNUP_TEXT = re.compile(r"create (an |your )?account|sign ?up|register|new (user|candidate)|"
                         r"(create|choose|set) (a |your )?password", re.I)
SIGNUP_LINK = re.compile(r"^\s*(create (an |your )?account|sign ?up|register|new user\??.*|"
                         r"don'?t have an account\??.*)\s*$", re.I)
CHECK_EMAIL = re.compile(r"(check|verify|confirm) your (email|inbox)|we('ve| have) (just )?sent (you )?(an? )?"
                         r"(email|link|message)|verification (email|link)", re.I)


def mark_fields(obs):
    boxes = [f for f in obs["fields"] if f["type"] in {"text", "number", "tel", "password"} and not f.get("hidden")
             and f.get("maxlength") == 1]
    split = len(boxes) >= 4          # a code split over one-character boxes
    for f in obs["fields"]:
        f["auth_code"] = (f["type"] in {"text", "number", "tel"} and not f.get("hidden")
                          and bool(CODE_LABEL.search(f.get("label") or "")) and not NOT_CODE.search(f.get("label") or "")
                          or f.get("autocomplete") == "one-time-code" or (split and f in boxes))
        if split and f in boxes:
            f["type"] = "text" if f["type"] == "password" else f["type"]


def secret_fields(obs):
    return [f for f in obs["fields"] if not f.get("hidden") and (f["type"] == "password" or f.get("auth_code"))]


def host_of(obs):
    return urlparse(obs["url"]).hostname or "local"


def detect(obs):
    """None | 'phone' | 'code' | 'signup' | 'signin' | 'email_link'."""
    vis = [f for f in obs["fields"] if not f.get("hidden")]
    pw = [f for f in vis if f["type"] == "password"]
    codes = [f for f in vis if f.get("auth_code")]
    text = obs.get("text", "")
    if any(f["type"] == "file" for f in vis):
        return None          # the application form itself
    if codes and PHONE_CHECK.search(text):
        return "phone"
    if codes:
        return "code"
    if pw:
        if len(pw) >= 2 or any(f.get("autocomplete") == "new-password" for f in pw):
            return "signup"
        if any(f.get("autocomplete") == "current-password" for f in pw):
            return "signin"
        # A sign-in page often links to "Create account": judge by the page's title and heading, not its links.
        head = (obs.get("title", "") + " " + text[:200])
        offers_signup = any(SIGNUP_LINK.match(b.get("text") or "") for b in obs["buttons"] + obs.get("links", []))
        return "signup" if SIGNUP_TEXT.search(head) and not offers_signup else "signin"
    if CHECK_EMAIL.search(text[:2000]) and not [f for f in vis if f["type"] not in {"checkbox", "radio"}]:
        return "email_link"
    return None


class Auth:
    def __init__(self, run):
        self.run = run
        self.since = None          # codes and links must be newer than the first credential the agent sent
        self.tried_signup = False

    @property
    def email(self):
        return self.run.bank.get("contact.email")

    def _hints(self, host):
        words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", self.run.job.get("company") or "")}
        words.add(vault.site_key(host).split(".")[0])
        return sorted(words)

    def handle(self, page, obs, kind, hosts):
        """'acted' after typing or clicking; None when the secrets are in and the page's other fields and its button
        are next; ('paused'|'handoff', reason) to stop."""
        host = host_of(obs)
        if kind == "phone":
            return ("handoff", "the site wants a phone/SMS check: please finish this step yourself")
        if kind == "email_link":
            return self._email_link(page, obs, host, hosts)
        if kind == "code":
            return self._code(page, obs, host, hosts)
        saved = vault.get(host)
        if kind == "signin" and not (saved and saved.get("complete")):
            # No account yet (or a sign-up that never finished): open the site's own sign-up page.
            link = next((b for b in obs["buttons"] + obs.get("links", []) if SIGNUP_LINK.match(b.get("text") or "")), None)
            if link and not self.tried_signup:
                self.tried_signup = True
                self.run._click(page, obs, link, False, hosts)
                return "acted"
            return ("paused", f"no saved account for {vault.site_key(host)} and no sign-up link found")
        entry = vault.create(host, self.email) if kind == "signup" else vault.get(host)
        if entry["username"] != self.email:
            return ("paused", f"the saved account for {vault.site_key(host)} uses another email")
        for f in [f for f in obs["fields"] if f["type"] == "password" and not f.get("hidden")]:
            if f.get("value") == pg.masked(entry["password"]):
                continue
            action = {"kind": "password", "field": f["id"], "value": entry["password"]}
            guard.check_secret(action, obs, hosts, entry["password"])
            pg.act(page, {"kind": "fill", "field": f["id"], "value": entry["password"]}, obs)
            self.since = self.since or state.now()
            self.run._log(obs, {"kind": "password", "field": f["id"], "label": f.get("label")}, "ok",
                          f"{'new' if kind == 'signup' else 'saved'} account on {vault.site_key(host)}")
            return "acted"
        return None

    def _code(self, page, obs, host, hosts):
        boxes = [f for f in obs["fields"] if f.get("auth_code") and not f.get("hidden")]
        field = boxes[0]
        typed = "".join(str(f.get("value") or "") for f in boxes)
        if typed and (len(boxes) == 1 or len(typed) >= len(boxes)):
            return None
        if self.run.attempts["code_entered"] >= 2:
            return ("paused", "the emailed code was not accepted")
        since = self.since or state.ago(minutes=15)
        hints = self._hints(host)
        code = mailbox.wait_for(lambda: next((c for h in hints if (c := mailbox.find_code(h, since))), None),
                                config.CODE_WAIT_SECONDS)
        if not code:
            return ("paused", f"no emailed code from {vault.site_key(host)} within {config.CODE_WAIT_SECONDS}s")
        action = {"kind": "code", "field": field["id"], "value": code}
        guard.check_secret(action, obs, hosts, code)
        self.run.attempts["code_entered"] += 1
        if len(boxes) > 1:
            # One character per box: clear them, then type the code from the first box as a person would.
            for b in boxes:
                pg._loc(page, b["id"]).fill("", timeout=5000)
            pg._loc(page, field["id"]).click(timeout=5000)
            page.keyboard.type(code, delay=120)
        else:
            pg.act(page, {"kind": "fill", "field": field["id"], "value": code}, obs)
        self.run._log(obs, {"kind": "code", "field": field["id"]}, "ok", "emailed code entered")
        return "acted"

    def _email_link(self, page, obs, host, hosts):
        since = self.since or state.ago(minutes=15)
        ok = lambda h: guard.host_allowed(h, hosts)  # noqa: E731
        hints = self._hints(host)
        link = mailbox.wait_for(lambda: next((u for h in hints if (u := mailbox.find_link(h, ok, since))), None),
                                config.CODE_WAIT_SECONDS)
        if not link:
            return ("paused", f"no verification email from {vault.site_key(host)} within {config.CODE_WAIT_SECONDS}s")
        self.run._log(obs, {"kind": "goto", "url": urlparse(link).hostname}, "ok", "opened the emailed verify link")
        page.goto(link, wait_until="domcontentloaded", timeout=45000)
        vault.mark(host, verified=True)
        return "acted"


SIGNUP_USING = re.compile(r"^\s*(sign ?up|register|create (an )?account) (using|with) [\w.&\- ]+\s*$", re.I)
SIGNIN_CHOICE = re.compile(r"^\s*(sign ?in|log ?in)( (using|with) [\w.&\- ]+)?\s*$", re.I)


def has_account(hosts):
    return any(s["complete"] and guard.host_allowed(s["site"], hosts) for s in vault.sites())


def chooser_pick(obs, hosts):
    """A 'how do you want to sign in' page: 'Create an account' when the agent has none for this company, else the
    site's own sign-in (never Google/LinkedIn/Facebook, never the employee login: the deny list removes those)."""
    if not re.search(r"\bsign ?in\b|\blog ?in\b", obs.get("text", "")[:3000], re.I):
        return None
    items = [b for b in pg.clickables(obs) if not b.get("disabled") and not guard.off_limits(b)]
    if not has_account(hosts):
        # "Create an account", else "Sign up using <the company>" (the deny list has removed Google/LinkedIn/...).
        return (next((b for b in items if SIGNUP_LINK.match(b.get("text") or "")), None)
                or next((b for b in items if SIGNUP_USING.match(b.get("text") or "")), None))
    return next((b for b in items if SIGNIN_CHOICE.match(b.get("text") or "")), None)


def auth_button(obs):
    """The button that sends the credentials (Sign in, Create account, Next, Verify)."""
    for b in obs["buttons"]:
        t = b.get("text") or ""
        if not b.get("disabled") and guard.AUTH_BUTTON.match(t) and not guard.BUTTON_DENY.search(t):
            return b
    return None
