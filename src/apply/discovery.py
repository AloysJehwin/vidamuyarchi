"""Job discovery from the public job-board APIs of Greenhouse, Lever and Ashby (read-only GETs, no scraping, no
login), plus triage. `detect` finds which ATS and board token each company in config/companies.csv uses and saves
the result in config/ats_boards.csv, which can also be edited by hand."""
import csv
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import config
import state

INDIA = re.compile(r"\bindia\b|bengaluru|bangalore|hyderabad|pune|chennai|mumbai|delhi|gurgaon|gurugram|noida|apac|anywhere|global|worldwide", re.I)
ELSEWHERE = re.compile(r"\b(us|usa|u\.s\.|united states|america|canada|uk|united kingdom|europe|emea|eu|germany|france|"
                       r"spain|netherlands|ireland|poland|brazil|mexico|latam|australia|japan|singapore|israel|"
                       r"[A-Z][a-z]+, (CA|NY|WA|TX|MA|IL|CO|GA|NC|OR|FL))\b", re.I)
BOARDS_CSV = config.ROOT / "config" / "ats_boards.csv"
UA = "Mozilla/5.0 (job-search assistant; read-only)"


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=config.HTTP_TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        config.log(f"GET {url} failed: {e}")
        return None


def _iso(ts):
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).replace(microsecond=0).isoformat()
    return str(ts)


# ── per-ATS fetchers → common job dicts ──────────────────────────────────────
def greenhouse(token, company):
    data = _get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=false")
    if not data or "jobs" not in data:
        return None
    return [{"job_id": f"greenhouse:{token}:{j['id']}", "ats": "greenhouse", "board": token, "external_id": str(j["id"]),
             "company": company, "title": j.get("title", ""), "location": (j.get("location") or {}).get("name", ""),
             "url": j.get("absolute_url", ""), "apply_url": j.get("absolute_url", ""),
             "posted_at": _iso(j.get("first_published") or j.get("updated_at")), "raw": j} for j in data["jobs"]]


def greenhouse_questions(token, job_id):
    """The form's own question list, so answers can be planned before a browser opens."""
    data = _get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}?questions=true")
    if not data:
        return None
    out = []
    for q in data.get("questions", []) + [q for sec in data.get("compliance", []) or [] for q in sec.get("questions", [])]:
        for f in q.get("fields", []):
            t = {"input_text": "text", "textarea": "textarea", "input_file": "file", "multi_value_single_select": "select",
                 "multi_value_multi_select": "checkbox", "input_hidden": "hidden"}.get(f.get("type"), f.get("type"))
            out.append({"id": f.get("name"), "label": q.get("label", ""), "type": t, "required": bool(q.get("required")),
                        "options": [{"label": v.get("label", "")} for v in f.get("values") or []]})
    return out


def lever(site, company):
    data = _get(f"https://api.lever.co/v0/postings/{site}?mode=json")
    if not isinstance(data, list):
        return None
    out = []
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        if j.get("workplaceType") == "remote" and "remote" not in loc.lower():
            loc = (loc + " (Remote)").strip()
        out.append({"job_id": f"lever:{site}:{j['id']}", "ats": "lever", "board": site, "external_id": j["id"],
                    "company": company, "title": j.get("text", ""), "location": loc, "url": j.get("hostedUrl", ""),
                    "apply_url": j.get("applyUrl") or (j.get("hostedUrl", "").rstrip("/") + "/apply"),
                    "posted_at": _iso(j.get("createdAt")), "raw": {k: j.get(k) for k in ("id", "text", "categories",
                                                                                          "workplaceType")}})
    return out


def ashby(name, company):
    data = _get(f"https://api.ashbyhq.com/posting-api/job-board/{name}?includeCompensation=false")
    if not data or "jobs" not in data:
        return None
    out = []
    for j in data["jobs"]:
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = (loc + " (Remote)").strip()
        out.append({"job_id": f"ashby:{name}:{j['id']}", "ats": "ashby", "board": name, "external_id": j["id"],
                    "company": company, "title": j.get("title", ""), "location": loc, "url": j.get("jobUrl", ""),
                    "apply_url": j.get("applyUrl") or j.get("jobUrl", ""), "posted_at": _iso(j.get("publishedAt")),
                    "raw": {k: j.get(k) for k in ("id", "title", "department", "team", "employmentType")}})
    return out


FETCH = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}


# ── detection ────────────────────────────────────────────────────────────────
def _candidates(key, name):
    base = {key, name}
    out = []
    for b in base:
        b = (b or "").strip().lower()
        for c in (re.sub(r"[^a-z0-9]", "", b), re.sub(r"[^a-z0-9]+", "-", b).strip("-"), b.split()[0] if b else ""):
            if c and c not in out:
                out.append(c)
    return out


def load_boards():
    if not BOARDS_CSV.exists():
        return []
    with BOARDS_CSV.open(newline="", encoding="utf-8") as fh:
        return [r for r in csv.DictReader(fh) if r.get("ats") and r.get("token")]


def detect(companies=None, limit=None):
    """Probe each company's likely board token on every ATS. Writes config/ats_boards.csv (keeps manual rows)."""
    rows = companies if companies is not None else _companies_csv()
    known = {(r["company_key"]): r for r in load_boards()}
    found, probed = [], 0
    for c in rows[: limit or None]:
        if c["key"] in known or c.get("exclude") == "1":
            continue
        probed += 1
        hit = None
        for token in _candidates(c["key"], c["name"]):
            for ats, fn in FETCH.items():
                jobs = fn(token, c["name"])
                if jobs is not None:
                    hit = {"company_key": c["key"], "company": c["name"], "ats": ats, "token": token, "jobs": len(jobs)}
                    break
            if hit:
                break
        if hit:
            found.append(hit)
            known[c["key"]] = hit
            config.log(f"detect: {c['name']} → {hit['ats']}:{hit['token']} ({hit['jobs']} jobs)")
    BOARDS_CSV.parent.mkdir(parents=True, exist_ok=True)
    with BOARDS_CSV.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["company_key", "company", "ats", "token", "jobs"])
        w.writeheader()
        for r in sorted(known.values(), key=lambda r: r["company_key"]):
            w.writerow({k: r.get(k, "") for k in w.fieldnames})
    return {"probed": probed, "found": found, "total_boards": len(known)}


def _companies_csv():
    with config.COMPANIES_CSV.open(newline="", encoding="utf-8") as fh:
        return [{"key": r["key"], "name": r["name"], "exclude": (r.get("exclude") or "0").strip()}
                for r in csv.DictReader(fh)]


# ── triage ───────────────────────────────────────────────────────────────────
def _excluded_companies(bank):
    names = set(bank.excluded_companies()) if bank else set()
    try:
        names |= {r["name"].lower() for r in _companies_csv() if r["exclude"] == "1"}
    except (OSError, KeyError):
        pass
    engine = config.ROOT / "src" / "engine"
    if (engine / "private_profile.py").exists():
        sys.path.insert(0, str(engine))
        try:
            import private_profile  # noqa: WPS433
            names |= {n.lower() for n in getattr(private_profile, "EXCLUDED_COMPANIES", ())}
        except Exception:  # noqa: BLE001
            pass
    return names


def triage(job, excluded, conn=None):
    title, loc = (job.get("title") or "").lower(), (job.get("location") or "").lower()
    if any(re.search(rf"\b{re.escape(x)}\b", (job.get("company") or "").lower()) for x in excluded if x):
        return "skip", "excluded company"
    if not any(k in title for k in config.TITLE_INCLUDE):
        return "skip", "title not in include list"
    hit = next((k for k in config.TITLE_EXCLUDE if re.search(rf"\b(?:{k})\b", title)), None)
    if hit:
        return "skip", f"title has '{hit}'"
    if config.LOCATIONS and not any(k in loc for k in config.LOCATIONS):
        return "skip", "location"
    # "Software Engineer (Japan, Singapore)" with a remote location: the title names where the role is.
    where = " ".join(re.findall(r"\(([^)]*)\)", title)) + " " + (title.rsplit(" - ", 1)[-1] if " - " in title else "")
    if ELSEWHERE.search(where) and not INDIA.search(where):
        return "skip", "title names another country"
    if not INDIA.search(loc):
        # "Remote" alone is fine; "San Francisco (Remote)" or "Remote - Estonia" means remote within another country.
        rest = re.sub(r"\b(remote|hybrid|work from home|wfh|anywhere)\b|[()\-,/|;]", " ", loc).strip()
        if rest or ELSEWHERE.search(loc):
            return "skip", "remote but tied to another country"
    if job.get("posted_at"):
        try:
            posted = datetime.fromisoformat(job["posted_at"].replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - posted).days > config.MAX_POSTING_AGE_DAYS:
                return "skip", "older than the posting-age limit"
        except ValueError:
            pass
    if conn is not None:
        app = state.application(conn, job_id=job["job_id"])
        if app and app["status"] in {"submitted", "confirmed", "submitting"}:
            return "skip", "already applied"
        if state.company_recent(conn, job.get("company") or "") >= config.PER_COMPANY_30D:
            return "skip", "per-company 30-day cap"
    return "apply", ""


def discover(conn, bank=None, boards=None):
    boards = boards if boards is not None else load_boards()
    excluded = _excluded_companies(bank)
    stats = {"boards": 0, "jobs": 0, "apply": 0, "skip_reasons": {}}
    for b in boards:
        jobs = FETCH[b["ats"]](b["token"], b.get("company") or b["token"]) or []
        stats["boards"] += 1
        for j in jobs:
            verdict, reason = triage(j, excluded, conn)
            j.update(verdict=verdict, reason=reason)
            state.upsert_job(conn, j)
            stats["jobs"] += 1
            if verdict == "apply":
                stats["apply"] += 1
            else:
                stats["skip_reasons"][reason] = stats["skip_reasons"].get(reason, 0) + 1
    conn.commit()
    return stats
