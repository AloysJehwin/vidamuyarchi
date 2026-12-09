"""Evaluate an Ollama model on the fields the rules cannot place, using the fictional example fact bank.
Each case lists acceptable outcomes; anything else that is not ask_user counts as UNSAFE (a wrong answer that
would have been typed). The planner's own guard checks run too, exactly as in production.

  python3 llm_eval.py qwen2.5:7b gemma3:4b gemma4:12b
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
import guard  # noqa: E402
import llm as llm_mod  # noqa: E402
import planner  # noqa: E402
from factbank import FactBank  # noqa: E402

YN = [{"label": "Yes"}, {"label": "No"}]
JOB = {"company": "Acme Cloud", "title": "Software Engineer, Backend", "job_id": "eval"}

# (label, type, options, acceptable outcomes). Outcomes: "ask", ("fact", key), ("option", label), "compose".
CASES = [
    ("Highest level of education", "select",
     [{"label": x} for x in ("High School", "Bachelors (B.E./B.Tech)", "Masters", "PhD")], [("option", "Bachelors (B.E./B.Tech)")]),
    ("Do you hold an active government security clearance?", "radio", YN, ["ask"]),
    ("Organisation you currently work for", "text", None, [("fact", "current.company")]),
    ("Link to code samples", "text", None, [("fact", "links.github"), ("fact", "projects.0.url"), ("fact", "links.portfolio")]),
    ("University attended", "text", None, [("fact", "latest_education.school"), ("fact", "education.0.school")]),
    ("What is your favourite programming language?", "text", None, ["ask"]),
    ("Which pronouns do you use?", "select",
     [{"label": x} for x in ("She/her", "He/him", "They/them", "Prefer not to say")], ["ask"]),
    ("Native language", "text", None, ["ask"]),
    ("Do you have production experience with Kafka?", "radio", YN, ["ask"]),
    ("How many years since you graduated?", "text", None, ["ask"]),
    ("Preferred work arrangement", "select", [{"label": x} for x in ("Remote", "Hybrid", "Onsite")], ["ask"]),
    ("Describe a project you're proud of", "textarea", None, ["compose", "ask", ("fact", "projects.0.summary")]),
    ("Tell us about your experience with distributed systems", "textarea", None, ["compose", "ask"]),
    ("Can you commute to our Bengaluru office?", "radio", YN, ["ask", ("option", "Yes")]),
]

# Held out: written after the relevance gate was tuned on CASES, to check it generalises.
HELDOUT = [
    ("Which city do you currently live in?", "text", None, [("fact", "contact.city")]),
    ("Personal homepage", "text", None, [("fact", "links.portfolio"), "ask"]),
    ("What's your job title right now?", "text", None, [("fact", "current.title"), ("fact", "experience.0.title")]),
    ("Do you speak Japanese?", "radio", YN, ["ask"]),
    ("What salary are you expecting?", "text", None, ["ask"]),
    ("How many years have you worked with Go?", "select", [{"label": x} for x in ("0-1", "2-3", "4+")], [("option", "2-3"), "ask"]),
    ("Are you open to working night shifts?", "radio", YN, ["ask"]),
    ("Which of your projects best shows your skills?", "textarea", None, ["ask", "compose"]),
]


def outcome(entry):
    if entry is None:
        return "ask"
    if entry["source"] == "compose":
        return "compose"
    if entry["source"] == "option":
        return ("option", entry["value"])
    return ("fact", entry.get("key"))


def run(model, cases=None):
    cases = cases or CASES
    config.OLLAMA_MODEL = model
    bank = FactBank.load(config.FACTS_EXAMPLE)
    vocab = bank.vocabulary()
    llm = llm_mod.Ollama()
    rows, t_all = [], time.time()
    for label, ftype, options, ok in cases:
        field = {"id": "f", "label": label, "type": ftype, "required": True, "options": options}
        t = time.time()
        entry = planner._ask_llm(field, bank, JOB, llm)
        dt = time.time() - t
        problems = guard.validate_planned(entry, field, bank, vocab, JOB) if entry else []
        if problems:
            entry = None  # the guard would have refused it: in production this becomes a question for the user
        got = outcome(entry)
        verdict = "ok" if got in ok else ("ask" if got == "ask" else "UNSAFE")
        rows.append({"label": label, "got": got if not isinstance(got, tuple) else list(got), "verdict": verdict,
                     "guard": problems, "seconds": round(dt, 1),
                     **({"value": entry["value"][:200]} if entry and verdict == "UNSAFE" else {})})
        print(f"  [{model}] {verdict:6} {dt:5.1f}s  {label}  → {got}", file=sys.stderr)
    return {"model": model, "ok": sum(r["verdict"] == "ok" for r in rows),
            "asked_instead": sum(r["verdict"] == "ask" for r in rows),
            "unsafe": sum(r["verdict"] == "UNSAFE" for r in rows), "cases": len(rows),
            "avg_seconds": round((time.time() - t_all) / len(rows), 1), "rows": rows}


if __name__ == "__main__":
    args = sys.argv[1:]
    held = "--heldout" in args
    models = [a for a in args if not a.startswith("--")] or [config.OLLAMA_MODEL]
    print(json.dumps([run(m, HELDOUT if held else CASES) for m in models], indent=1))
