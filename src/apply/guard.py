"""Deterministic checks between the planner (rules or LLM) and the browser. Nothing reaches the page without
passing here. Every refusal names its reason so it shows up in the review packet."""
import re
from urllib.parse import urlparse

import config
from factbank import NUM_RE, WORD_RE

# Words that may appear capitalised in composed text without being in the fact bank.
COMMON = set("""
a about after all also am an and any are as at be been being both but by can could day did do does each even every
for from get had has have he her here hi him his how i i'd i'll i'm i've if in into is it it's its just like love
make many me more most much my need no not now of on one only or other our out over own please really role same
see she should so some still such team teams than thank thanks that the their them then there these they this
those through to too under up us very want was we we'd well were what when where which while who why will with
work working would yes you your yours dear hello best regards sincerely kind cheers looking forward opportunity
interested excited apply applying position engineering engineer software backend systems product problems build
built day-to-day side end care simple operate stay resume attached considered company
""".split())

# Technologies the claim check knows by name: mentioning one that is not in the bank is an invented claim.
TECH = set("""
go golang python java javascript typescript rust c++ c# ruby php scala kotlin swift elixir haskell
kubernetes k8s docker terraform ansible helm aws gcp azure lambda s3 ec2 postgres postgresql mysql mongodb redis
kafka rabbitmq elasticsearch cassandra dynamodb spark hadoop airflow flink snowflake bigquery graphql grpc rest
react angular vue next.js node.js nodejs django flask fastapi spring rails laravel pytorch tensorflow jax
llm llms rag langchain openai linux bash git jenkins ci/cd microservices
""".split())

BUTTON_DENY = re.compile(r"withdraw|delete|remove account|sign out|log ?out|pay|purchase|buy|apply with (linkedin|"
                         r"indeed|google|seek)|sign in with|connect|share|refer a friend|unsubscribe", re.I)
SUBMIT_RE = re.compile(r"^\s*(submit( application)?|send application|apply|finish|complete application)\s*$", re.I)


class Refused(Exception):
    pass


# ── composed text ──────────────────────────────────────────────────────────
def claim_check(text, vocab, extra_words=()):
    """Reject text that introduces a number, name, technology, link, email or phone not in the fact bank.
    extra_words: words allowed for this job only (the employer's name, the job title)."""
    problems = []
    if len(text) > config.COMPOSE_MAX_CHARS:
        problems.append(f"too long ({len(text)} > {config.COMPOSE_MAX_CHARS})")
    allowed = vocab["words"] | {w.lower() for e in extra_words for w in WORD_RE.findall(e)}
    for url in re.findall(r"https?://\S+", text):
        if url.rstrip(".,)") not in vocab["urls"]:
            problems.append(f"link not in fact bank: {url}")
    for em in re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text):
        if em not in vocab["emails"]:
            problems.append(f"email not in fact bank: {em}")
    scrubbed = re.sub(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.]+", " ", text)
    for n in re.findall(r"(\d+(?:\.\d+)?)\+?\s*(?:years?|yrs?)\b", scrubbed, re.I):
        if n not in vocab.get("years", set()):
            problems.append(f"years claim not in fact bank: {n}")
    for n in NUM_RE.findall(scrubbed):
        if n.replace(",", "") not in vocab["numbers"]:
            problems.append(f"number not in fact bank: {n}")
    for w in WORD_RE.findall(scrubbed):
        lw = w.lower()
        if lw in allowed or lw in COMMON:
            continue
        if lw in TECH:
            problems.append(f"technology not in fact bank: {w}")
        elif any(c.isupper() for c in w):
            problems.append(f"name not in fact bank: {w}")
    return sorted(set(problems))


# ── planned values ─────────────────────────────────────────────────────────
def validate_planned(entry, field, bank, vocab, job):
    """entry = {"source": "fact"|"option"|"compose"|"file"|"skip", "key"?, "value"}. Returns a list of problems."""
    src, value = entry.get("source"), entry.get("value")
    if src == "skip":
        return [] if not field.get("required") else ["required field left blank"]
    if src == "fact":
        expected = bank.get(entry.get("key", ""), company=job.get("company"))
        if expected is None:
            return [f"unknown fact key {entry.get('key')}"]
        if entry.get("derived"):
            return [] if str(value) in derived_values(expected) else [f"value {value!r} not derived from {entry['key']}"]
        return [] if str(value) == str(expected) else [f"value differs from fact {entry['key']}"]
    if src == "option":
        opts = [o["label"] for o in field.get("options") or []]
        values = value if isinstance(value, list) else [value]
        bad = [v for v in values if v not in opts]
        return [f"option not on page: {b}" for b in bad]
    if src == "file":
        return [] if value and value == bank.get("resume_file") else ["only the resume file may be uploaded"]
    if src == "compose":
        return claim_check(str(value or ""), vocab, extra_words=(job.get("company", ""), job.get("title", "")))
    return [f"unknown source {src!r}"]


def derived_values(expected):
    """Harmless reformatting of a fact: digits only (phone, notice days), year only, plain 'Yes'/'No'."""
    s = str(expected)
    out = {s, s.strip()}
    digits = re.sub(r"\D", "", s)
    if digits:
        out.add(digits)
    if re.match(r"^\d{4}-\d{2}", s):
        out.update({s[:4], s[5:7] + "/" + s[:4]})
    return out


# ── browser actions ────────────────────────────────────────────────────────
def check_action(action, obs, plan, job, approved=False, allowed_hosts=()):
    kind = action.get("kind")
    if kind in {"fill", "select", "check", "upload"}:
        fid = action.get("field")
        field = next((f for f in obs["fields"] if f["id"] == fid), None)
        if field is None:
            raise Refused(f"field {fid} is not on the page")
        if field.get("type") == "password":
            raise Refused("password fields are for the user")
        entry = plan.get(fid) or plan.get(field.get("plan_key", ""))
        if entry is None:
            raise Refused(f"no approved plan for field {field.get('label')!r}")
        if action.get("value") != entry.get("value"):
            raise Refused(f"value for {field.get('label')!r} differs from the plan")
        return
    if kind == "click":
        btn = next((b for b in obs["buttons"] if b["id"] == action.get("button")), None)
        if btn is None:
            raise Refused("button is not on the page")
        text = btn.get("text", "")
        if BUTTON_DENY.search(text):
            raise Refused(f"button {text!r} is on the deny list")
        if btn.get("submit") or SUBMIT_RE.match(text):
            # "Apply now" on a page with no resume upload yet only opens the form: nothing can be submitted yet.
            opening = action.get("opening") and not any(f.get("type") == "file" and not f.get("hidden") for f in obs["fields"])
            if not approved and not opening:
                raise Refused("submit needs an approved application")
        href = btn.get("href")
        if href and allowed_hosts and urlparse(href).hostname not in allowed_hosts:
            raise Refused(f"link leaves the job site: {href}")
        return
    if kind in {"scroll", "wait", "ask", "done", "stop"}:
        return
    raise Refused(f"unknown action {kind!r}")
