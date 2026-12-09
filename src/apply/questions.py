"""Question matcher: form label → where its answer comes from in the fact bank, and fact value → one of the page's
own options. Pure rules, no LLM. What these rules cannot place returns None and goes to the planner's fallback
(the LLM if enabled, otherwise the user's question queue)."""
import re

# (label pattern, fact key). First match wins, so specific rules come before general ones.
RULES = [
    # Work authorization and sponsorship: the US variants first, the bank keeps them separately.
    (r"\bsponsor.*\b(u\.?s\.?|united states|h-?1b)\b|\b(u\.?s\.?|united states|h-?1b)\b.*\bsponsor", "answers.sponsorship_required_us"),
    (r"\bsponsor", "answers.sponsorship_required"),
    (r"\bauthori[sz]ed.*\b(u\.?s\.?|united states)\b|\b(u\.?s\.?|united states)\b.*\bauthori[sz]", "answers.work_authorization_us"),
    (r"\b(legally )?(authori[sz]ed|eligible|permit(ted)?) to work\b|\bwork (authori[sz]ation|permit)\b", "answers.work_authorization_india"),
    (r"\bpreferred (first )?name\b", "identity.preferred_name"),
    (r"\bfirst name\b|\bgiven name\b|^first$", "identity.first_name"),
    (r"\blast name\b|\bsurname\b|\bfamily name\b|^last$", "identity.last_name"),
    (r"^(full )?name\b|\bfull name\b|\byour name\b|^name\s*\*?$", "identity.full_name"),
    (r"\bpronouns?\b", "identity.pronouns"),
    (r"\be-?mail\b", "contact.email"),
    (r"\bphone\b|\bmobile\b|\bcontact number\b", "contact.phone"),
    (r"\blinkedin\b", "links.linkedin"),
    (r"\bgithub\b|\bcode samples?\b|\bsource code\b", "links.github"),
    (r"\bportfolio\b|\bpersonal (web)?site\b|\bwebsite\b|\bother url\b", "links.portfolio"),
    (r"\btwitter\b|\bx\.com\b", "links.twitter"),
    (r"\bcurrent (company|employer|organi[sz]ation)\b|^company$|\bmost recent (company|employer)\b|"
     r"\b(company|organi[sz]ation|employer) you (currently )?work (for|at)\b|"
     r"\bcurrent or (previous|most recent) (company|employer)\b|\bwhere have you most recently worked\b", "current.company"),
    (r"\bcurrent (job )?title\b|\bcurrent (role|position|designation)\b|\bmost recent title\b|"
     r"\bcurrent or (previous|most recent) (job )?title\b", "current.title"),
    (r"\b(school|university|college|institution)\b", "latest_education.school"),
    (r"\bdegree\b(?!.*\bfield\b)", "latest_education.degree"),
    (r"\bfield of study\b|\bdiscipline\b|\bmajor\b|\bspeciali[sz]ation\b", "latest_education.field"),
    (r"\bgraduation (year|date)\b|\byear of graduation\b|\bend (date )?year\b", "latest_education.end_year"),
    (r"\bhighest (level of )?education\b", "answers.highest_education"),
    (r"\b(cgpa|gpa|grade|percentage)\b", "latest_education.grade"),
    (r"\bpostal\b|\bzip\b|\bpin ?code\b", "contact.postal_code"),
    (r"\bcountry\b(?!.*(authori|sponsor|citizen))", "contact.country"),
    (r"\bstate\b|\bprovince\b", "contact.state"),
    (r"\b(current )?(city|location)\b(?!.*(relocat|willing|prefer))", "contact.city"),
    (r"\baddress\b", "contact.address"),
    (r"\bnotice period\b.*\bdays\b|\bdays\b.*\bnotice\b", "answers.notice_period_days"),
    (r"\bnotice period\b|\bhow soon can you (join|start)\b", "answers.notice_period"),
    (r"\bearliest start date\b|\bwhen can you (start|join)\b|\bavailab(le|ility) to (start|join)\b|^start date$", "answers.start_date"),
    (r"\bstart (date )?year\b", "latest_education.start_year"),
    (r"\bcurrent (ctc|salary|compensation)\b", "answers.current_ctc"),
    (r"\b(expected|desired) (ctc|salary|compensation|pay)\b|\bsalary expectations?\b", "answers.expected_ctc"),
    (r"\brelocat", "answers.willing_to_relocate"),
    (r"\b(open to|comfortable with) (working )?remote|\bremote work\b", "answers.open_to_remote"),
    (r"\b(on-?site|in.office|hybrid)\b", "answers.open_to_onsite"),
    (r"\bhow did you (hear|find|learn)\b|\bsource\b|\breferral source\b", "answers.how_heard"),
    (r"\b(previously|ever) (been )?(employed|worked) (at|for|with) (us|this company|[A-Z][\w&.]*)|\bformer employee\b|"
     r"\bworked (at|for) [A-Z][\w&.]* (before|previously)\b", "answers.previously_employed_here"),
    (r"\b(were you|are you being) referred\b|\breferred by\b", "answers.referred"),
    (r"\b(18|eighteen) years\b|\bover the age\b|\blegal age\b", "answers.over_18"),
    (r"\bbackground (check|verification)\b", "answers.background_check_consent"),
    (r"\bprivacy\b|\bdata (processing|protection)\b|\bconsent\b|\bgdpr\b", "answers.privacy_consent"),
    (r"^(race|ethnicity)\b", "answers.race"),
    (r"\bhispanic\b|\blatin[oax]\b", "answers.hispanic_latino"),
    (r"\bgender\b|\bsex\b", "answers.gender"),
    (r"\brace\b|\bethnicity\b", "answers.race"),
    (r"\bveteran\b", "answers.veteran"),
    (r"\bdisabilit", "answers.disability"),
    (r"\bwhy (do you want to|would you like to|are you interested|.*\bjoin\b)|\bwhy (us|this company)\b|"
     r"\binterest(ed)? in (this role|working|joining)\b|\bwhat (excites|attracts|draws) you\b", "essays.why_company"),
    (r"\bcover letter\b|\badditional information\b|\banything else\b", "essays.cover_letter"),
    (r"\btotal (years of )?(professional |work |relevant )?experience\b|\byears of (professional |work |relevant |industry )?experience\b(?!.*\b(with|in|using)\b)", "years_experience"),
]
_RULES = [(re.compile(p, re.I), k) for p, k in RULES]
SKILL_YEARS_RE = re.compile(r"\byears?\b.*\b(?:experience|exp)\b.*\b(?:with|in|using|of)\s+([A-Za-z0-9+#.\- ]{1,30}?)\s*[?*:]*$|"
                            r"\bhow many years\b.*\b(?:with|in|using)\s+([A-Za-z0-9+#.\- ]{1,30}?)\s*[?*:]*$", re.I)
RESUME_RE = re.compile(r"\bresume\b|\bcv\b|\bcurriculum vitae\b", re.I)
COVER_FILE_RE = re.compile(r"\bcover letter\b", re.I)


def clean_label(label):
    return re.sub(r"\s+", " ", (label or "").replace("*", " ").replace(" ", " ")).strip()


def match(label, field_type=None):
    """Label → ("fact", key) | ("skill", name) | ("resume", None) | ("cover_file", None) | None."""
    text = clean_label(label)
    if field_type == "file":
        if RESUME_RE.search(text):
            return ("resume", None)
        if COVER_FILE_RE.search(text):
            return ("cover_file", None)
        return None
    m = SKILL_YEARS_RE.search(text)
    if m:
        return ("skill", (m.group(1) or m.group(2)).strip(" .?"))
    for rx, key in _RULES:
        if rx.search(text):
            return ("fact", key)
    return None


# ── option mapping ─────────────────────────────────────────────────────────
YES = {"yes", "y", "true", "i am", "i do", "i will", "i agree", "agree", "i consent", "i acknowledge", "accept"}
NO = {"no", "n", "false", "i am not", "i do not", "i don't", "i will not", "disagree"}
DECLINE = re.compile(r"decline|prefer not|don'?t wish|do not wish|not to (say|answer|disclose)|choose not|"
                     r"rather not|do not want to answer|i don'?t want to answer", re.I)


def _norm(s):
    return re.sub(r"[^a-z0-9+#]+", " ", (s or "").lower()).strip()


def _polarity(s):
    n = _norm(s)
    if n in YES or n.startswith(("yes ", "i am authorized", "i am legally", "i will require", "i do require")):
        return "yes"
    if n in NO or n.startswith(("no ", "i am not", "i do not", "i don t", "i will not")):
        return "no"
    return None


def _range_of(label):
    """'1-3 years' → (1, 3); '5+' → (5, inf); 'Less than 1' → (0, 1); '2' → (2, 2)."""
    n = (label or "").lower().replace("–", "-").replace("—", "-")
    if re.search(r"less than|under|<|fewer than|no experience|none", n):
        m = re.search(r"(\d+(?:\.\d+)?)", n)
        return (0.0, float(m.group(1)) if m else 0.0, True)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)", n)
    if m:
        return (float(m.group(1)), float(m.group(2)), False)
    m = re.search(r"(\d+(?:\.\d+)?)\s*\+|(?:more than|over|at least)\s*(\d+(?:\.\d+)?)", n)
    if m:
        return (float(m.group(1) or m.group(2)), float("inf"), False)
    m = re.fullmatch(r"\D*(\d+(?:\.\d+)?)\D*", n)
    if m:
        v = float(m.group(1))
        return (v, v, False)
    return None


def map_option(value, options):
    """Fact value → the exact label of one page option, or None. Never 'the closest'."""
    if value is None or not options:
        return None
    labels = [o["label"] for o in options if o.get("label") and not o.get("placeholder")]
    v = str(value).strip()
    for lab in labels:
        if lab.strip().lower() == v.lower():
            return lab
    nv = _norm(v)
    for lab in labels:
        if _norm(lab) == nv:
            return lab
    if DECLINE.search(v):
        hits = [lab for lab in labels if DECLINE.search(lab)]
        return hits[0] if len(hits) == 1 else None
    pol = _polarity(v)
    if pol:
        hits = [lab for lab in labels if _polarity(lab) == pol]
        return hits[0] if len(hits) == 1 else None
    num = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(years?|yrs?|days?)?\s*", v.lower())
    if num:
        x = float(num.group(1))
        hits = []
        for lab in labels:
            r = _range_of(lab)
            if r and ((r[2] and x < r[1]) or (not r[2] and r[0] <= x <= r[1])):
                hits.append(lab)
        return hits[0] if len(hits) == 1 else None
    # A unique option that contains the whole fact value (e.g. "Bachelor's Degree" in "Bachelor's Degree (B.E./B.Tech)").
    hits = [lab for lab in labels if nv and nv in _norm(lab)]
    return hits[0] if len(hits) == 1 else None
