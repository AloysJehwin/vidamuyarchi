"""Planner: decides, field by field, where each answer comes from. Order of trust:
saved user answer → question rules → option mapping → LLM (picks a fact key / option, never free facts) → ask user.
Every entry is checked by guard.validate_planned before it is accepted."""
import json
import re

import guard
import questions
import state

LLM_SYSTEM = """You help fill a job application form. You never invent facts.
You are given one form field and a list of FACT KEYS with short previews from the applicant's fact bank.
Reply with exactly one JSON object:
  {"fact": "<one of the fact keys>"}                       when one fact answers the field directly
  {"fact": "<fact key>", "option": "<exact option text>"} when the field has options and that fact selects one
  {"compose": "<text>"}                                    only for long free-text fields, built ONLY from the facts
  {"ask_user": true}                                       when no fact answers it, or you are unsure
Never pick an option or write text that the facts do not support. Unsure means ask_user.
A skill, language, preference or opinion that is not in the facts is UNKNOWN, not "No": ask_user.
Do not calculate or infer new facts (ages, durations, dates); only copy what a key holds."""


ALTERNATES = {"contact.city": ["contact.state", "contact.country"], "contact.state": ["contact.country"]}


def norm_label(label):
    return re.sub(r"[^a-z0-9]+", " ", questions.clean_label(label).lower()).strip()[:160]


def _entry(field, source, value, key=None, why="", **kw):
    return {"field": field["id"], "label": field.get("label", ""), "type": field.get("type"),
            "source": source, "key": key, "value": value, "why": why, **kw}


def _for_fact_value(field, key, value, bank, why):
    """Turn a fact value into an entry fit for this field type, or None if it does not fit."""
    ftype = field.get("type")
    if value is None or value == "":
        return None
    if ftype == "combobox" and not field.get("options"):
        # Options load only after typing (async search): the browser layer types the fact and picks the one
        # option it maps to, or the step fails and the field is queued.
        return _entry(field, "fact", str(value), key, why + " (search)")
    if ftype in {"select", "radio", "combobox"} or (ftype == "checkbox" and field.get("options")):
        opt = questions.map_option(value, field.get("options"))
        if opt is None and key in ALTERNATES:
            # "Location" with a country list: the country is the same fact at a coarser grain.
            for alt in ALTERNATES[key]:
                alt_value = bank.get(alt)
                opt = questions.map_option(alt_value, field.get("options"))
                if opt:
                    return _entry(field, "option", opt, alt, why + f" → option for {alt}={alt_value!r}")
        return _entry(field, "option", opt, key, why + f" → option for {value!r}") if opt else None
    if ftype == "textarea" and questions._polarity(value) and not key.startswith(("essays.", "custom_answers.")):
        # A bare yes/no in a free-text box means the rule matched the wrong question: never send it.
        return None
    if ftype == "checkbox":
        pol = questions._polarity(value)
        return _entry(field, "fact", value, key, why) if pol else None
    if ftype == "number":
        digits = re.sub(r"[^\d.]", "", str(value))
        # Only facts that ARE quantities may be reduced to their digits ("30 days" → 30 for notice days);
        # "30 days after offer" is not a year, a count of anything else, or a salary.
        numeric_keys = ("answers.notice_period", "answers.expected_ctc", "answers.current_ctc", "years_experience",
                        "skills.", "custom_answers.", "latest_education.end_year", "latest_education.start_year")
        if not digits or not key.startswith(numeric_keys):
            return None
        return _entry(field, "fact", digits, key, why, derived=digits != str(value))
    return _entry(field, "fact", str(value), key, why)


def plan_field(field, bank, job, conn=None, llm=None):
    """Returns (entry or None, problem or None). None entry + problem means: ask the user."""
    company = job.get("company")
    ftype = field.get("type")
    label = field.get("label", "")
    nl = norm_label(label)

    if ftype == "file":
        if re.search(r"autofill|auto-fill|parse", label, re.I):
            return _entry(field, "skip", None, why="resume autofill upload: fields are filled one by one instead"), None
        kind = questions.match(label, "file")
        if kind and kind[0] == "resume":
            return _entry(field, "file", bank.get("resume_file"), "resume_file", "resume upload"), None
        if not field.get("required"):
            return _entry(field, "skip", None, why="optional upload"), None
        return None, "required upload that is not the resume"

    # 1. an answer the user already gave for this exact question
    custom = bank.get(f"custom_answers.{nl}")
    if custom is not None:
        e = _for_fact_value(field, f"custom_answers.{nl}", custom, bank, "saved answer")
        if e:
            return e, None

    # 2. rules
    m = questions.match(label, ftype)
    if m and m[0] == "fact":
        value = bank.get(m[1], company=company)
        e = _for_fact_value(field, m[1], value, bank, f"rule → {m[1]}")
        if e:
            return e, None
        if value in (None, "") and not field.get("required"):
            return _entry(field, "skip", None, m[1], "fact is empty; optional field"), None
    elif m and m[0] == "skill":
        years = bank.skill_years(m[1])
        if years is not None:
            key = next(k for k in (bank.data.get("skills") or {}) if k.lower() == m[1].lower())
            e = _for_fact_value(field, f"skills.{key}", str(years), bank, f"years with {m[1]}")
            if e:
                return e, None

    # 3. LLM fallback: it may only point at fact keys / page options
    if llm is not None and llm.name != "none":
        e = _ask_llm(field, bank, job, llm)
        if e:
            return e, None

    if not field.get("required"):
        return _entry(field, "skip", None, why="optional and not in the fact bank"), None
    return None, "no fact answers this required field"


# ── relevance gate for LLM picks ───────────────────────────────────────────
# A model may point at a real fact that answers a different question ("privacy consent: Yes" for "native
# language"). Its pick is accepted only when the label's wording fits the kind of fact it chose.
KEY_HINTS = [
    ("identity.", r"\bname\b|pronoun"),
    ("contact.email", r"e-?mail"),
    ("contact.phone", r"phone|mobile|contact number"),
    ("contact.", r"\bcity\b|location|based|\bstate\b|country|postal|\bzip\b|address|reside|\blive\b"),
    ("links.linkedin", r"linkedin"),
    ("links.github", r"github|\bcode\b|repo|sample"),
    ("links.portfolio", r"portfolio|website|\bsite\b|\burl\b|\blink\b|sample"),
    ("links.", r"twitter|\bx\b"),
    ("current.", r"compan|employer|organi[sz]ation|work for|\btitle\b|\brole\b|position|designation"),
    ("experience.", r"compan|employer|organi[sz]ation|\btitle\b|\brole\b|position"),
    ("latest_education.", r"school|universit|college|institut|degree|education|stud|major|discipline|graduat|gpa|grade"),
    ("education.", r"school|universit|college|institut|degree|education|stud|major|discipline|graduat|gpa|grade"),
    ("projects.", r"project|built|\bcode\b|sample|portfolio"),
    ("years_experience", r"years?\b.*experience|experience.*\byears?"),
    ("skills.all", r"skills|technolog|tech stack|\bstack\b|tools"),
    ("essays.", r"\bwhy\b|interest|cover letter|about (yourself|you)|motivat|additional|anything else"),
]
OPINION = re.compile(r"favou?rite|prefer(red|ence)?\b|\bbest\b|\bmost\b|\bleast\b|hardest|proud|dream|ideal", re.I)
QUANTITY = re.compile(r"how (many|long|much)|number of|years since|\bage\b", re.I)


def relevant(key, label, ftype, value):
    """Is fact `key` a sensible answer to a field labelled `label`? Used only for LLM picks."""
    text = questions.clean_label(label).lower()
    if key.startswith("custom_answers."):
        return False  # exact saved answers are matched before the LLM is asked
    if ftype == "textarea" and not (key.startswith("essays.") or re.match(r"projects\.\d+\.summary$", key)):
        return False
    if OPINION.search(text) and not key.startswith("essays."):
        return False
    if QUANTITY.search(text) and not re.fullmatch(r"\s*\d+(\.\d+)?\s*", str(value or "")):
        return False
    if key.startswith("skills.") and key != "skills.all":
        return key.split(".", 1)[1].lower() in text
    if key.startswith("answers."):
        name = key.split(".", 1)[1]
        rule = next((rx for rx, k in questions._RULES if k == key), None)
        if rule is not None and rule.search(text):
            return True
        words = [w for w in name.split("_") if len(w) > 3 and w not in {"required", "here"}]
        return any(w in text for w in words)
    for prefix, hint in KEY_HINTS:
        if key.startswith(prefix) or key == prefix:
            return re.search(hint, text) is not None
    return False


def _ask_llm(field, bank, job, llm):
    opts = [o["label"] for o in field.get("options") or [] if not o.get("placeholder")]
    prompt = (f"Company: {job.get('company')}\nRole: {job.get('title')}\n"
              f"FIELD label: {field.get('label')!r}\nFIELD type: {field.get('type')}\n"
              f"FIELD required: {bool(field.get('required'))}\n"
              f"FIELD options: {json.dumps(opts) if opts else 'none (free text)'}\n\n"
              f"FACT KEYS:\n{json.dumps(bank.describe_keys(), indent=0, ensure_ascii=False)}")
    reply = llm.ask_json(LLM_SYSTEM, prompt) or {}
    if reply.get("ask_user") or not reply:
        return None
    if reply.get("fact"):
        key = reply["fact"]
        value = bank.get(key, company=job.get("company"))
        if value is None or not relevant(key, field.get("label", ""), field.get("type"), value):
            return None
        if opts and reply.get("option") in opts:
            # The LLM linked a fact to an option our rules could not map; flagged for the reviewer.
            return _entry(field, "option", reply["option"], key, f"llm: {key}={value!r} → option", llm_mapped=True)
        e = _for_fact_value(field, key, value, bank, f"llm → {key}")
        if e:
            e["llm_mapped"] = True
        return e
    if reply.get("compose") and field.get("type") == "textarea":
        return _entry(field, "compose", str(reply["compose"]).strip(), None, "llm composed from facts", llm_mapped=True)
    return None


def plan_fields(fields, bank, job, conn=None, llm=None, existing=None):
    """Plan every visible field not already planned. Returns (plan, pending) where pending lists the fields
    the user has to answer; each one is also put in the question queue."""
    plan = dict(existing or {})
    pending = []
    vocab = bank.vocabulary()
    for f in fields:
        pk = f.get("plan_key") or f["id"]
        if pk in plan or f.get("hidden") or f.get("disabled") or f.get("type") == "password":
            continue
        entry, problem = plan_field(f, bank, job, conn, llm)
        if entry:
            problems = guard.validate_planned(entry, f, bank, vocab, job)
            if problems:
                entry, problem = None, "; ".join(problems)
        if entry:
            entry["field"] = pk
            plan[pk] = entry
            continue
        pending.append({"field": pk, "label": f.get("label"), "type": f.get("type"),
                        "options": [o["label"] for o in f.get("options") or []], "problem": problem})
        if conn is not None:
            state.queue_question(conn, norm_label(f.get("label", "")), f.get("label", ""), f.get("type"),
                                 [o["label"] for o in f.get("options") or []], job.get("job_id"))
    return plan, pending
