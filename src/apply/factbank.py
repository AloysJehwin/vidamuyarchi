"""The fact bank: the only source of truth for anything typed into a form.

Facts are addressed by dotted keys ("contact.email", "answers.notice_period", "experience.0.company",
"essays.why_company"). Derived keys ("current.company", "latest_education.degree", ...) are computed here, never by
the LLM. The bank also yields the vocabulary that guard.claim_check uses to reject invented claims."""
import json
import re
from pathlib import Path

import config

WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]*[A-Za-z0-9+#]|[A-Za-z]")
NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
DATE_RE = re.compile(r"\b(\d{4})-\d{2}(?:-\d{2})?\b")


class FactBank:
    def __init__(self, data, path=None):
        self.data = data
        self.path = Path(path) if path else None
        self._flat = {}
        self._flatten("", data)
        self._derive()

    # ── loading ────────────────────────────────────────────────────────────
    @classmethod
    def load(cls, path=None, allow_example=False):
        p = Path(path) if path else config.FACTS_FILE
        if not p.exists():
            if not allow_example:
                raise FileNotFoundError(f"fact bank missing: {p} (copy config/facts.example.json and fill it in)")
            p = config.FACTS_EXAMPLE
        return cls(json.loads(p.read_text(encoding="utf-8")), p)

    @property
    def is_example(self):
        return self.path is not None and self.path.resolve() == config.FACTS_EXAMPLE.resolve()

    def _flatten(self, prefix, node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k.startswith("_"):
                    continue
                self._flatten(f"{prefix}.{k}" if prefix else k, v)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                self._flatten(f"{prefix}.{i}", v)
            if node and all(isinstance(v, str) for v in node):
                self._flat[prefix] = ", ".join(node)
        elif node is not None:
            self._flat[prefix] = node if isinstance(node, str) else str(node)

    def _derive(self):
        exp = self.data.get("experience") or []
        cur = next((e for e in exp if e.get("current")), exp[0] if exp else None)
        if cur:
            for k in ("company", "title", "start", "location"):
                if cur.get(k):
                    self._flat[f"current.{k}"] = cur[k]
        edu = self.data.get("education") or []
        if edu:
            latest = max(edu, key=lambda e: e.get("end", ""))
            for k in ("school", "degree", "field", "start", "end", "grade"):
                if latest.get(k):
                    self._flat[f"latest_education.{k}"] = latest[k]
            if latest.get("end"):
                self._flat["latest_education.end_year"] = latest["end"][:4]
                self._flat["latest_education.start_year"] = (latest.get("start") or "")[:4]
        skills = self.data.get("skills") or {}
        if skills:
            self._flat["skills.all"] = ", ".join(skills)
        resume = self.data.get("resume_file")
        if resume:
            rp = Path(resume)
            self._flat["resume_file"] = str(rp if rp.is_absolute() else config.ROOT / rp)

    # ── access ─────────────────────────────────────────────────────────────
    def get(self, key, company=None):
        v = self._flat.get(key)
        if v is None:
            return None
        if company and "{company}" in v:
            v = v.replace("{company}", company)
        return v

    def keys(self):
        return sorted(self._flat)

    def describe_keys(self, limit=60):
        """Key → short preview, for the LLM to pick from (it chooses keys, not text)."""
        out = {}
        for k in self.keys():
            if k.startswith(("experience.", "education.", "projects.")) and ".bullets." in k:
                continue
            v = self._flat[k]
            if not str(v).strip():
                continue  # an empty fact cannot answer anything; offering it only invites a guess
            out[k] = v if len(v) <= limit else v[:limit] + "…"
        return out

    def skill_years(self, name):
        skills = self.data.get("skills") or {}
        for k, v in skills.items():
            if k.lower() == name.lower():
                return v
        return None

    def excluded_companies(self):
        return {c.strip().lower() for c in self.data.get("excluded_companies") or [] if c.strip()}

    # ── vocabulary for the claim check ─────────────────────────────────────
    def vocabulary(self):
        """Words, numbers, links and emails that composed text may use. File paths are left out, and dates
        (YYYY-MM) contribute only their year, so stray digits cannot vouch for an invented number."""
        vals = [str(v) for k, v in self._flat.items() if k != "resume_file"]
        text = "\n".join(vals)
        words = {w.lower() for w in WORD_RE.findall(text)}
        nums = set()
        for v in vals:
            v = DATE_RE.sub(lambda m: m.group(1), v)
            nums |= {n.replace(",", "") for n in NUM_RE.findall(v)}
        years = {str(y) for y in (self.data.get("skills") or {}).values()} | {str(self.data.get("years_experience", ""))}
        urls = set(re.findall(r"https?://\S+", text))
        emails = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text))
        return {"words": words, "numbers": nums, "urls": urls, "emails": emails, "years": years - {""}}
