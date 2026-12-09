"""Explore a company's own careers site: find openings that fit the resume, then hand each to the agent loop.

Start URL: config/careers_sites.csv (hand-editable), else a Brave Search API lookup when APPLY_BRAVE_API_KEY is set.
On the site the explorer reads every link with the text around it, keeps the ones whose title and location pass the
same triage as the job-board discovery, types only configured search terms into a search box, and otherwise lets the
navigator (local vision model, Claude when stuck) pick which link or button leads to the job list. Each opening it
keeps is confirmed on its own page (title + an Indian location or remote) before it is queued as a 'portal' job."""
import csv
import hashlib
import json
import re
import urllib.parse
import urllib.request

import config
import discovery
import guard
import page as pg
import state
import vault

SEARCH_BOX = re.compile(r"search|keyword|job title|what|role|position|find jobs", re.I)
LOCATION_BOX = re.compile(r"location|city|where", re.I)


def sites():
    if not config.CAREERS_CSV.exists():
        return {}
    with open(config.CAREERS_CSV, newline="", encoding="utf-8") as f:
        return {r["company"].strip().lower(): r for r in csv.DictReader(f) if r.get("company")}


def search_careers(company):
    """First search hit that looks like the company's careers site (Brave Search API; None without a key)."""
    if not config.BRAVE_API_KEY:
        return None
    q = urllib.parse.quote(f"{company} careers jobs India")
    req = urllib.request.Request(f"https://api.search.brave.com/res/v1/web/search?q={q}&count=10",
                                 headers={"Accept": "application/json", "X-Subscription-Token": config.BRAVE_API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=config.HTTP_TIMEOUT) as r:
            results = json.load(r).get("web", {}).get("results", [])
    except Exception as e:  # noqa: BLE001
        config.log(f"brave search failed for {company}: {e}")
        return None
    for res in results:
        url = res.get("url", "")
        if re.search(r"linkedin|glassdoor|indeed|naukri|ambitionbox|wikipedia|levels\.fyi|instahyre|foundit", url):
            continue
        if re.search(r"career|jobs|join|work-with-us|hiring", url, re.I):
            return url
    return None


def hosts_for(company, start, extra=""):
    host = urllib.parse.urlparse(start).hostname or ""
    slug = re.sub(r"[^a-z0-9]+", "", company.lower())
    out = {vault.site_key(host), f"tenant:{slug}"}
    out |= {h.strip().lower() for h in re.split(r"[;\s]+", extra or "") if h.strip()}
    return sorted(h for h in out if h)


def _job_link_ok(link, excluded):
    """Title passes triage; location from the text around the link when it has one."""
    title = link["text"]
    ctx = link.get("context") or ""
    probe = {"company": "", "title": title, "location": ctx or "India"}
    verdict, reason = discovery.triage(probe, excluded)
    return verdict == "apply" or (reason == "location" and not ctx)


def explore(company, conn, bank, nav=None, headed=None, url=None, limit=None):
    from playwright.sync_api import sync_playwright
    limit = limit or config.EXPLORE_MAX_JOBS
    site = sites().get(company.lower(), {})
    start = url or site.get("url") or search_careers(company)
    if not start:
        return {"ok": False, "error": f"no careers URL for {company}: add it to config/careers_sites.csv "
                                      "(or set APPLY_BRAVE_API_KEY)"}
    hosts = hosts_for(company, start, site.get("hosts", ""))
    excluded = discovery._excluded_companies(bank)
    if any(re.search(rf"\b{re.escape(x)}\b", company.lower()) for x in excluded if x):
        return {"ok": False, "error": f"{company} is excluded"}
    headed = config.HEADED if headed is None else headed
    found, searched, log = {}, set(), []
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(config.CHROME_PROFILE), headless=not headed,
                                                   channel=config.BROWSER_CHANNEL or None,
                                                   viewport={"width": 1280, "height": 900}, locale="en-IN")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(start, wait_until="domcontentloaded", timeout=45000)
            _settle(page)
            last_fp, same = None, 0
            for step in range(1, 26):
                obs = pg.observe(page)
                host = urllib.parse.urlparse(obs["url"]).hostname or ""
                if urllib.parse.urlparse(obs["url"]).scheme in {"http", "https"} and not guard.host_allowed(host, hosts):
                    log.append(f"left the company's sites ({host}); back")
                    page.go_back()
                    _settle(page)
                    continue
                if obs["captcha"]:
                    return _result(company, start, found, log, "handoff",
                                   "the careers site shows a CAPTCHA/human check: open it yourself once")
                for link in obs.get("links", []):
                    if link["href"] not in found and _job_link_ok(link, excluded):
                        found[link["href"]] = link
                if len(found) >= limit * 3 or (found and step >= 4):
                    break
                same = same + 1 if obs["fingerprint"] == last_fp else 0
                last_fp = obs["fingerprint"]
                boxes = [f for f in obs["fields"] if not f.get("hidden") and f["type"] in {"text", "search", "combobox"}]
                where = next((f for f in boxes if LOCATION_BOX.search(f.get("label") or "")), None)
                box = next((f for f in boxes if f is not where
                            and SEARCH_BOX.search((f.get("label") or "") + " " + f.get("name", ""))), None)
                if box and box["id"] not in searched:
                    term = config.SEARCH_TERMS[len(searched) % len(config.SEARCH_TERMS)]
                    place = bank.get("contact.country") or "India"
                    if where:
                        _type(page, obs, where, place, hosts, places=[place])
                        log.append(f"location {place!r}")
                    _type(page, obs, box, term, hosts)
                    searched.add(box["id"])
                    log.append(f"searched {term!r}")
                    _settle(page)
                    continue
                choice = _navigate(nav, obs, page, company, hosts, hard=same >= config.NAV_ESCALATE_AFTER)
                if choice:
                    guard.check_action({"kind": "click", "button": choice["id"]}, obs, {}, {}, False, hosts)
                    log.append(f"clicked {choice['text']!r}")
                    pg.act(page, {"kind": "click", "button": choice["id"]}, obs)
                    _settle(page)
                    continue
                page.mouse.wheel(0, 900)
                page.wait_for_timeout(1500)
                if same >= 4:
                    break
            jobs = []
            for href, link in list(found.items())[: limit * 3]:
                if len(jobs) >= limit:
                    break
                job = _confirm(page, company, href, link, hosts, excluded, start, conn)
                if job:
                    jobs.append(job)
            return _result(company, start, {j["url"]: j for j in jobs}, log, "ok", "", jobs=jobs, candidates=len(found))
        finally:
            ctx.close()


def _type(page, obs, field, value, hosts, places=()):
    """Type a search term or a place into a search/location box (plain or suggest-as-you-type) and choose the
    matching suggestion when one appears; otherwise press Enter."""
    import questions
    guard.check_action({"kind": "search", "field": field["id"], "value": value, "places": list(places)},
                       obs, {}, {}, False, hosts)
    el = pg._loc(page, field["id"])
    el.click(timeout=10000)
    el.fill(value, timeout=10000)
    page.wait_for_timeout(1500)
    opts = page.get_by_role("option")
    labels = [t.strip() for t in opts.all_inner_texts()] if opts.count() else []
    pick = questions.map_option(value, [{"label": t} for t in labels]) if labels else None
    if pick is not None:
        opts.nth(labels.index(pick)).click(timeout=10000)
    else:
        page.keyboard.press("Enter")
    page.wait_for_timeout(800)


def _confirm(page, company, href, link, hosts, excluded, start, conn):
    try:
        page.goto(href, wait_until="domcontentloaded", timeout=45000)
        _settle(page)
    except Exception as e:  # noqa: BLE001
        config.log(f"explore: could not open {href}: {e}")
        return None
    text = page.inner_text("body")[:6000]
    m = discovery.INDIA.search(text) or re.search(r"\bremote\b", text, re.I)
    location = (link.get("context") if discovery.INDIA.search(link.get("context") or "") else None) or \
        (m.group(0) if m else "")
    # The link text often runs title and location together; the job page's own heading is the title.
    try:
        heading = page.locator("h1").first.inner_text(timeout=3000).strip()
    except Exception:  # noqa: BLE001
        heading = ""
    raw = link["text"]
    cut = discovery.INDIA.search(raw) or discovery.ELSEWHERE.search(raw) or re.search(r"\bposted\b", raw, re.I)
    from_link = (raw[:cut.start()] if cut and cut.start() > 8 else raw).strip(" ,·|-")
    title = heading if heading and len(heading) < 140 and heading.lower() in raw.lower() else from_link
    link = {**link, "text": title}
    job = {"company": company, "title": title, "location": location}
    verdict, reason = discovery.triage(job, excluded)
    if verdict != "apply":
        config.log(f"explore: skip {link['text']!r}: {reason}")
        return None
    site = vault.site_key(urllib.parse.urlparse(href).hostname or "")
    jid = f"portal:{site}:{hashlib.sha1(href.encode()).hexdigest()[:12]}"
    row = {"job_id": jid, "ats": "portal", "board": site, "external_id": hashlib.sha1(href.encode()).hexdigest()[:12],
           "company": company, "title": link["text"], "location": location, "url": href, "apply_url": href,
           "posted_at": None, "verdict": "apply", "reason": "", "raw": {"hosts": hosts, "found_on": start}}
    state.upsert_job(conn, row)
    conn.commit()
    return {"job_id": jid, "title": link["text"], "location": location, "url": href}


def _navigate(nav, obs, page, company, hosts, hard=False):
    if not nav or nav.name == "none":
        return None
    allowed = [b for b in pg.clickables(obs)
               if not guard.off_limits(b) and not guard.SUBMIT_RE.match(b["text"] or "")
               and not (b.get("href") and urllib.parse.urlparse(b["href"]).scheme in {"http", "https"}
                        and not guard.host_allowed(urllib.parse.urlparse(b["href"]).hostname, hosts))][:120]
    if not allowed:
        return None
    ids = {b["id"] for b in allowed}
    prompt = (f"Goal: on {company}'s careers site, reach the list of open software engineering jobs in India "
              "(search results or a filtered job list). Do not open sign-in, do not leave the site. Which ONE link "
              "or button gets closer? Reply {\"id\": \"<id>\", \"why\": \"<few words>\"} or {\"none\": true}."
              f"\nPage: {obs.get('title', '')} {obs['url'][:150]}\nChoices: "
              + json.dumps([{"id": b["id"], "text": b["text"]} for b in allowed], ensure_ascii=False)
              + "\nPage text: " + obs["text"][:1200])
    try:
        png = page.screenshot()
    except Exception:  # noqa: BLE001
        png = None
    system = "You steer a browser for a job seeker. Reply with one JSON object only."
    if hasattr(nav, "local"):
        reply = nav.ask_json(system, prompt, png, hard=hard, valid=lambda r: r.get("id") in ids) or {}
    else:
        reply = nav.ask_json(system, prompt, png) or {}
    return next((b for b in allowed if b["id"] == reply.get("id")), None)


def _settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:  # noqa: BLE001
        pass
    page.wait_for_timeout(800)


def _result(company, start, found, log, status, reason, **extra):
    return {"ok": status == "ok", "status": status, "reason": reason, "company": company, "start": start,
            "steps": log[-15:], **extra}
